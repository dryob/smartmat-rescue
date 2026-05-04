"""SmartMat Lite fake API — pure Python stdlib.

用 http.server (HTTP/1.0 + Title-Case headers) 而不是 uvicorn，因為
ESP8266 HTTPClient 對 HTTP/1.1 + 全小寫 headers 的回應處理有問題 —
裝置會重複打 /s 但從不前進到 /sd / /m。

參考: https://qiita.com/kitazaki/items/37cc80ddca2ca43c3c04
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import mqtt_bridge

LOG = logging.getLogger("smartmat")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

DB_PATH = Path(os.getenv("SMARTMAT_DB", "/data/smartmat.db"))
POLL_INTERVAL = int(os.getenv("SMARTMAT_POLL_INTERVAL", "300"))
# Hard cap on incoming POST body. ESP8266 backlog dumps observed ~1100 bytes;
# 256 KB is comfortably above that and small enough to reject obvious abuse cheaply.
_MAX_BODY_BYTES = int(os.getenv("SMARTMAT_MAX_BODY_BYTES", "262144"))
_MAX_LIST_LIMIT = 500
UPSTREAM_BASE = os.getenv(
    "SMARTMAT_UPSTREAM_BASE",
    "http://measure.lite.smartmat.io/v1/device/version2",
)
PORT = int(os.getenv("PORT", "80"))


# ---------- DB ----------

def db_connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # busy_timeout = 10s; if another writer holds the lock, retry instead of bailing
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def db_init() -> None:
    with db_connect() as conn:
        # WAL gives us concurrent readers + one writer + crash safety.
        # synchronous=NORMAL is the recommended pairing for WAL on consumer hardware.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                id          TEXT PRIMARY KEY,
                wv          TEXT,
                mv          TEXT,
                first_seen  TEXT NOT NULL,
                last_seen   TEXT NOT NULL,
                tare_g      REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS measurements (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id   TEXT NOT NULL,
                weight_g    REAL,
                battery     REAL,
                power       INTEGER,
                rssi        INTEGER,
                measured_at TEXT NOT NULL,
                received_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_measurements_device_time
                ON measurements (device_id, measured_at);
            """
        )
        # Migration: 對舊資料庫補上 tare_g 欄位 (SQLite 沒有 IF NOT EXISTS for columns)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(devices)")}
        if "tare_g" not in cols:
            conn.execute("ALTER TABLE devices ADD COLUMN tare_g REAL NOT NULL DEFAULT 0")


def now_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def upsert_device(device_id: str, wv: str | None, mv: str | None) -> None:
    now = now_utc_str()
    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO devices (id, wv, mv, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                wv = COALESCE(excluded.wv, devices.wv),
                mv = COALESCE(excluded.mv, devices.mv),
                last_seen = excluded.last_seen
            """,
            (device_id, wv, mv, now, now),
        )


def _to_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> int | None:
    try:
        return int(float(v)) if v is not None else None
    except (TypeError, ValueError):
        return None


def _to_iso_utc(s: str) -> str:
    """裝置傳 '2026-04-24 00:15:53' (UTC)，轉 HA 要的 ISO8601 with Z."""
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_tare(device_id: str) -> float:
    with db_connect() as conn:
        row = conn.execute("SELECT tare_g FROM devices WHERE id=?", (device_id,)).fetchone()
        return float(row["tare_g"]) if row else 0.0


def set_tare(device_id: str, tare_g: float) -> None:
    with db_connect() as conn:
        conn.execute("UPDATE devices SET tare_g=? WHERE id=?", (tare_g, device_id))


# ---------- HTTP handler ----------

class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 + keep-alive 模擬真實雲端 (envoy) 回應
    # Node.js 版用這種格式證實能讓裝置正常走 cycle
    protocol_version = "HTTP/1.1"
    server_version = "envoy"
    sys_version = ""
    # ESP8266 進入 deep-sleep 或 Wi-Fi 掉線時不送 TCP FIN,沒 timeout 的話
    # 伺服器 thread 會永遠卡在 rfile.readline() 等下一個 keep-alive 請求 →
    # 長期執行下來 thread 累積,記憶體一路漲。30s idle 對 5 分鐘輪詢的裝置跟
    # 15s 自動重整的 dashboard 都綽綽有餘。
    timeout = 30

    def version_string(self) -> str:
        # 預設會回 "envoy " (尾空格)，去掉
        return self.server_version

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        LOG.info("%s - %s", self.address_string(), format % args)

    def do_POST(self) -> None:  # noqa: N802
        self._route()

    def do_GET(self) -> None:  # noqa: N802
        self._route()

    # ---- dispatch ----

    def _route(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        body_bytes = b""
        if self.command == "POST":
            # 解析 Content-Length 一定要驗證 — 畸形值 (負、非數字、超大) 不能直接 int()
            raw_cl = self.headers.get("Content-Length") or "0"
            try:
                n = int(raw_cl)
            except (TypeError, ValueError):
                # Body 沒讀,keep-alive 下會 stream desync;直接關連線比較安全
                self.close_connection = True
                self._send_text("invalid Content-Length", 400)
                return
            if n < 0 or n > _MAX_BODY_BYTES:
                self.close_connection = True
                self._send_text("Content-Length out of range", 411 if n < 0 else 413)
                return
            if n > 0:
                try:
                    body_bytes = self.rfile.read(n)
                except (ConnectionError, OSError):
                    # Client disappeared mid-body or socket timed out.
                    # Close so handle() loop doesn't retry on a dead/timed-out socket.
                    self.close_connection = True
                    return

        if path.startswith("/v1/device/"):
            # 裝置端點: headers + body 用 DEBUG 級別 (避免 INFO 把 X-SS-Key 等敏感頭印滿)
            if LOG.isEnabledFor(logging.DEBUG):
                hdrs = {k: v for k, v in self.headers.items()}
                LOG.debug("%s %s headers=%s body=%s",
                          self.command, path, hdrs, body_bytes.decode(errors="replace"))
            else:
                # INFO 只印路徑跟 device id，不暴露完整 body 跟 headers
                try:
                    quick = json.loads(body_bytes) if body_bytes else {}
                    did = quick.get("id") if isinstance(quick, dict) else None
                except Exception:
                    did = None
                LOG.info("%s %s id=%s", self.command, path, did)

        try:
            data = json.loads(body_bytes) if body_bytes else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {}

        try:
            if path == "/v1/device/version2/s":
                self._settings(data)
            elif path == "/v1/device/version2/sd":
                self._sync_time()
            elif path == "/v1/device/version2/m":
                self._measurement(data)
            elif path == "/v1/device/version2/i":
                self._info(data)
            elif path == "/":
                self._dashboard()
            elif path == "/devices":
                self._list_devices()
            elif path == "/measurements":
                self._list_measurements(parse_qs(parsed.query))
            elif path.startswith("/devices/") and path.endswith("/tare") and self.command == "POST":
                device_id = path[len("/devices/"):-len("/tare")]
                self._tare(device_id, parse_qs(parsed.query))
            elif path == "/healthz":
                self._send_json({"status": "ok"})
            else:
                # Unknown path → 404 (was: silent 200, hides client misbehavior)
                self._send_text("not found", 404)
        except (BrokenPipeError, ConnectionResetError):
            # client disconnected mid-response; nothing else we can do
            return
        except Exception:
            LOG.exception("handler error")
            try:
                self._send_text("internal error", 500)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # ---- device endpoints (match article verbatim) ----

    def _info(self, data: dict[str, Any]) -> None:
        device_id = data.get("id")
        if device_id:
            upsert_device(device_id, data.get("wv"), data.get("mv"))
            mqtt_bridge.on_device_seen(device_id)
        # 文章 Python 版對 /i 回 '""' (JSON 空字串) + application/json
        self._send_json_raw('""')

    def _settings(self, data: dict[str, Any]) -> None:
        device_id = data.get("id")
        if device_id:
            upsert_device(device_id, data.get("wv"), data.get("mv"))
            mqtt_bridge.on_device_seen(device_id)
        # 文章的 /s response 一字不差
        # 原文是穩態 capture；有些 ESP 韌體可能把 o:1 視為「伺服器 ready，去量測」
        # 若仍不行，換成 md:1 或反過來
        o_flag = int(os.getenv("SMARTMAT_O", "0"))
        md_flag = int(os.getenv("SMARTMAT_MD", "0"))
        body = (
            '{"i":' + str(POLL_INTERVAL)
            + ',"c":"' + UPSTREAM_BASE + '"'
            + ',"mr":0,"mrd":"","fr":0,"frd":""'
            + ',"o":' + str(o_flag)
            + ',"md":' + str(md_flag)
            + '}'
        )
        self._send_json_raw(body)

    def _sync_time(self) -> None:
        body = '{"d":"' + now_utc_str() + '","tz":"UTC"}'
        self._send_json_raw(body)

    def _measurement(self, data: dict[str, Any]) -> None:
        # Validate payload shape — return 400 instead of 500 on bad input.
        if not isinstance(data, dict):
            self._send_text("payload must be a JSON object", 400)
            return
        device_id = data.get("id")
        if not isinstance(device_id, str) or not device_id:
            self._send_text("missing or invalid 'id'", 400)
            return
        md_list = data.get("md")
        if md_list is None:
            md_list = []
        if not isinstance(md_list, list):
            self._send_text("'md' must be a list", 400)
            return

        upsert_device(device_id, None, None)
        # 即使沒有 weight (空 md array 或 weight=None) 也要更新 MQTT last_seen
        mqtt_bridge.on_device_seen(device_id)

        received = now_utc_str()
        battery = _to_float(data.get("b"))
        power = _to_int(data.get("p"))
        rssi = _to_int(data.get("r"))
        rows = []
        latest_weight = None
        for md in md_list:
            if not isinstance(md, dict):
                continue  # skip malformed entries instead of crashing
            try:
                weight = float(md.get("w")) if md.get("w") is not None else None
            except (TypeError, ValueError):
                weight = None
            # 裝置 RTC 掉電後會卡在 2018。不信任它 → measured_at 一律用 server 時間
            # 原始 device_d 另存進備註 (md.get('d') 就是裝置自己記的 d)
            measured_at = received
            rows.append((device_id, weight, battery, power, rssi, measured_at, received))
            if weight is not None:
                latest_weight = weight  # md 本身的順序當時序
        if rows:
            with db_connect() as conn:
                conn.executemany(
                    """
                    INSERT INTO measurements
                        (device_id, weight_g, battery, power, rssi, measured_at, received_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            # 推送最新一筆到 MQTT (舊 backlog 不個別推)
            if device_id and latest_weight is not None:
                tare = get_tare(device_id)
                # MQTT last_seen 用「伺服器收到時間」而非裝置自己的 measured_at
                # 原因: 裝置 RTC 掉電後會回到 2018-10-01，不可信
                mqtt_bridge.on_measurement(
                    device_id=device_id,
                    weight_g=latest_weight - tare,        # net
                    weight_raw_g=latest_weight,           # raw
                    battery=battery,
                    rssi=rssi,
                    measured_at_iso=_to_iso_utc(received),
                )

        body = '{"m":"OK","d":"' + received + '","tz":"UTC"}'
        self._send_json_raw(body)

    # ---- dashboard / JSON API ----

    def _list_devices(self) -> None:
        with db_connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    d.id, d.wv, d.mv, d.first_seen, d.last_seen, d.tare_g,
                    (SELECT weight_g FROM measurements WHERE device_id=d.id ORDER BY id DESC LIMIT 1) AS last_weight_raw,
                    (SELECT battery  FROM measurements WHERE device_id=d.id ORDER BY id DESC LIMIT 1) AS last_battery,
                    (SELECT rssi     FROM measurements WHERE device_id=d.id ORDER BY id DESC LIMIT 1) AS last_rssi,
                    (SELECT COUNT(*) FROM measurements WHERE device_id=d.id) AS total_measurements
                FROM devices d
                ORDER BY d.last_seen DESC
                """
            ).fetchall()

        now = datetime.now(timezone.utc)
        devices = []
        for r in rows:
            last_seen = datetime.strptime(r["last_seen"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            age_sec = int((now - last_seen).total_seconds())
            if age_sec < POLL_INTERVAL * 2:
                status = "online"
            elif age_sec < POLL_INTERVAL * 6:
                status = "stale"
            else:
                status = "offline"
            d = dict(r)
            raw = d["last_weight_raw"]
            tare = d["tare_g"] or 0.0
            d["last_weight"] = (raw - tare) if raw is not None else None  # net (displayed)
            d["age_seconds"] = age_sec
            d["status"] = status
            devices.append(d)
        self._send_json({"devices": devices, "count": len(devices), "poll_interval": POLL_INTERVAL})

    def _tare(self, device_id: str, qs: dict[str, list[str]]) -> None:
        with db_connect() as conn:
            exists = conn.execute("SELECT id FROM devices WHERE id=?", (device_id,)).fetchone()
            if not exists:
                self._send_json({"error": f"device not found: {device_id}"}, status=404)
                return
            explicit = (qs.get("g") or [None])[0]
            if explicit is not None:
                try:
                    tare = float(explicit)
                except ValueError:
                    self._send_json({"error": "invalid ?g= value"}, status=400)
                    return
            else:
                latest = conn.execute(
                    "SELECT weight_g FROM measurements WHERE device_id=? ORDER BY id DESC LIMIT 1",
                    (device_id,),
                ).fetchone()
                if not latest or latest["weight_g"] is None:
                    self._send_json(
                        {"error": "no measurements yet; use ?g=<grams> to set explicitly"},
                        status=400,
                    )
                    return
                tare = float(latest["weight_g"])
        set_tare(device_id, tare)
        LOG.info("tare set: device=%s tare_g=%.2f", device_id, tare)

        # 立刻把 MQTT 的 net 重量更新 (不等下次裝置 /m)
        with db_connect() as conn:
            row = conn.execute(
                """
                SELECT weight_g, battery, rssi, measured_at, received_at
                FROM measurements WHERE device_id=? ORDER BY id DESC LIMIT 1
                """,
                (device_id,),
            ).fetchone()
        if row and row["weight_g"] is not None:
            mqtt_bridge.on_measurement(
                device_id=device_id,
                weight_g=row["weight_g"] - tare,
                weight_raw_g=row["weight_g"],
                battery=row["battery"],
                rssi=row["rssi"],
                measured_at_iso=_to_iso_utc(row["received_at"]),
            )
        self._send_json({"device_id": device_id, "tare_g": tare})

    def _list_measurements(self, qs: dict[str, list[str]]) -> None:
        raw_limit = (qs.get("limit") or ["50"])[0]
        try:
            limit = max(1, min(int(raw_limit), _MAX_LIST_LIMIT))
        except (TypeError, ValueError):
            self._send_json({"error": "invalid 'limit'"}, status=400)
            return
        device_id = (qs.get("device_id") or [None])[0]
        with db_connect() as conn:
            if device_id:
                rows = conn.execute(
                    "SELECT * FROM measurements WHERE device_id=? ORDER BY id DESC LIMIT ?",
                    (device_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM measurements ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        self._send_json({"measurements": [dict(r) for r in rows], "count": len(rows)})

    def _dashboard(self) -> None:
        self._send_bytes(_DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8", 200)

    # ---- send helpers ----

    def _send_bytes(self, body: bytes, content_type: str, status: int) -> None:
        # 自己組 response 避開 Python 預設 header 順序
        # 匹配真實 envoy cloud: Date, Content-Type, Content-Length, Connection, x-envoy-*, server
        import email.utils as _eu
        self.log_request(status)
        # responses dict has all standard codes; fall back to "OK" for anything unusual
        reason = self.responses.get(status, ("Unknown",))[0]
        date_val = _eu.formatdate(timeval=None, localtime=False, usegmt=True)
        try:
            self.wfile.write(f"HTTP/1.1 {status} {reason}\r\n".encode())
            hdrs = [
                ("Date", date_val),
                ("Content-Type", content_type),
                ("Content-Length", str(len(body))),
                ("Connection", "keep-alive"),
                ("x-envoy-upstream-service-time", "10"),
                ("server", "envoy"),
            ]
            for k, v in hdrs:
                self.wfile.write(f"{k}: {v}\r\n".encode())
            self.wfile.write(b"\r\n")
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            # client gave up before we finished writing — log at debug, don't try again
            LOG.debug("response write failed (client gone): %s", e)
            # mark this connection unusable so handle() loop exits cleanly
            self.close_connection = True

    def _send_json_raw(self, body_str: str, status: int = 200) -> None:
        self._send_bytes(body_str.encode("utf-8"), "application/json; charset=utf-8", status)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        self._send_json_raw(json.dumps(obj, separators=(",", ":")), status=status)

    def _send_text(self, body_str: str, status: int) -> None:
        self._send_bytes(body_str.encode("utf-8"), "text/plain; charset=utf-8", status)


_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>SmartMat Dashboard</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  body { font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
         background:#0e1116; color:#d7dde4; margin:0; padding:20px; }
  h1 { font-size:18px; margin:0 0 16px; color:#fff; }
  .sub { color:#8a94a3; font-size:12px; margin-bottom:20px; }
  table { width:100%; border-collapse:collapse; }
  th, td { padding:8px 10px; border-bottom:1px solid #222831; text-align:left; font-size:13px; }
  th { color:#8a94a3; font-weight:normal; text-transform:uppercase; letter-spacing:.05em; font-size:11px; }
  .badge { padding:2px 8px; border-radius:10px; font-size:11px; }
  .online  { background:#1e3a28; color:#7cd992; }
  .stale   { background:#3a2f1e; color:#d9b17c; }
  .offline { background:#3a1e1e; color:#d97c7c; }
  .empty { color:#8a94a3; padding:30px 0; text-align:center; }
  tr:hover td { background:#161b22; }
  .footer { margin-top:20px; color:#8a94a3; font-size:11px; }
  a { color:#7cb9d9; }
  button { background:#2a3340; color:#d7dde4; border:1px solid #3a4755;
           padding:4px 10px; border-radius:4px; font-size:11px; cursor:pointer;
           font-family:inherit; }
  button:hover { background:#3a4755; }
  .tare-info { color:#8a94a3; font-size:10px; margin-top:2px; }
</style>
</head>
<body>
<h1>SmartMat Dashboard</h1>
<div class="sub">自動重新整理 每 15 秒 · poll interval <span id="pi">-</span>s</div>
<table>
  <thead>
    <tr>
      <th>狀態</th><th>Device ID</th><th>淨重 (g)</th><th>電量</th><th>RSSI</th>
      <th>最後一次</th><th>上傳數</th><th>fw/hw</th><th></th>
    </tr>
  </thead>
  <tbody id="tbody"><tr><td class="empty" colspan="9">讀取中…</td></tr></tbody>
</table>
<div class="footer">
  JSON: <a href="/devices">/devices</a> · <a href="/measurements">/measurements</a>
  · 歸零: <code>POST /devices/&lt;id&gt;/tare</code> (可加 <code>?g=X</code>)
</div>
<script>
async function refresh() {
  const r = await fetch('/devices'); const data = await r.json();
  document.getElementById('pi').textContent = data.poll_interval;
  const tb = document.getElementById('tbody');
  if (!data.devices.length) {
    tb.innerHTML = '<tr><td class="empty" colspan="9">尚無裝置連線，把 SmartMat 插電等 5 分鐘。</td></tr>';
    return;
  }
  tb.innerHTML = data.devices.map(d => {
    const raw = d.last_weight_raw;
    const tare = d.tare_g || 0;
    const net = d.last_weight;
    const weightCell = net == null ? '-' :
      `${net.toFixed(1)}<div class="tare-info">raw ${raw.toFixed(0)} − tare ${tare.toFixed(0)}</div>`;
    const b = d.last_battery == null ? '-' : (d.last_battery*100).toFixed(0) + '%';
    const rssi = d.last_rssi == null ? '-' : d.last_rssi;
    const age = d.age_seconds < 60 ? d.age_seconds+'s'
              : d.age_seconds < 3600 ? Math.round(d.age_seconds/60)+'m'
              : Math.round(d.age_seconds/3600)+'h';
    return `<tr>
      <td><span class="badge ${d.status}">${d.status}</span></td>
      <td>${d.id}</td><td>${weightCell}</td><td>${b}</td><td>${rssi}</td>
      <td>${d.last_seen} UTC (${age} ago)</td>
      <td>${d.total_measurements}</td>
      <td>${d.wv || '-'} / ${d.mv || '-'}</td>
      <td><button onclick="tare('${d.id}')">歸零</button></td>
    </tr>`;
  }).join('');
}
async function tare(id) {
  const raw = prompt('把 ' + id + ' 歸零\\n留空 = 用最新讀數當 0\\n或輸入自訂 offset (g):', '');
  if (raw === null) return;
  const url = raw === '' ? `/devices/${id}/tare` : `/devices/${id}/tare?g=${encodeURIComponent(raw)}`;
  const resp = await fetch(url, {method:'POST'});
  const body = await resp.json();
  if (!resp.ok) { alert('失敗: ' + (body.error || resp.status)); return; }
  refresh();
}
refresh(); setInterval(refresh, 15000);
</script>
</body>
</html>
"""


def _reannounce_all() -> None:
    """MQTT (re)connect 時呼叫，把 DB 裡所有裝置重新 publish discovery。"""
    try:
        with db_connect() as conn:
            for row in conn.execute("SELECT id FROM devices"):
                mqtt_bridge.on_device_seen(row["id"])
    except Exception:
        LOG.exception("reannounce failed")


def main() -> None:
    db_init()
    mqtt_bridge.start(reannounce_cb=_reannounce_all)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    LOG.info("SmartMat fake API on :%d (db=%s, poll=%ss)", PORT, DB_PATH, POLL_INTERVAL)
    server.serve_forever()


if __name__ == "__main__":
    main()
