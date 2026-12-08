"""
SucculentCare 後端 API
Flask + SQLite — 可部署到 Render.com 免費方案

API 端點：
  POST /api/data          ESP32 上傳感測資料
  GET  /api/status        PWA 取得最新狀態
  GET  /api/history       PWA 取得濕度歷史
  GET  /api/water-events  PWA 取得澆水記錄
  POST /api/water         PWA 手動觸發澆水
  GET  /api/ping          ESP32 喚醒時檢查是否有待執行指令
"""

import os
import time
import sqlite3
from flask import Flask, request, jsonify
from flask_cors import CORS

# ── 設定 ────────────────────────────────────────
DB_PATH    = os.environ.get('DB_PATH', 'succulent.db')
SECRET_KEY = os.environ.get('SECRET_KEY', '')
# 若設定了 SECRET_KEY，ESP32 POST 時需帶 header: X-API-Key: <key>
# 開發測試時可把 SECRET_KEY 設成空字串 '' 來關閉驗證

app = Flask(__name__)
CORS(app)   # 允許 GitHub Pages 的前端跨域呼叫

# ── 資料庫初始化 ─────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS readings (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         INTEGER NOT NULL,   -- Unix timestamp (seconds)
                moisture   INTEGER NOT NULL,   -- 0–100 %
                battery_v  REAL,               -- 電池電壓 (V)
                tank_ok    INTEGER DEFAULT 1,  -- 1=正常 0=需補水
                pump_on    INTEGER DEFAULT 0   -- 1=本次有澆水
            );

            CREATE TABLE IF NOT EXISTS water_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          INTEGER NOT NULL,
                duration_s  INTEGER NOT NULL,  -- 澆水秒數
                ml          INTEGER,           -- 估計水量 mL
                trigger     TEXT DEFAULT 'auto' -- 'auto' | 'manual'
            );

            CREATE TABLE IF NOT EXISTS config (
                key   TEXT PRIMARY KEY,
                value TEXT
            );

            -- 預設值
            INSERT OR IGNORE INTO config VALUES ('pending_water', '0');
            INSERT OR IGNORE INTO config VALUES ('threshold', '30');
        """)

init_db()

# ── 工具函式 ─────────────────────────────────────
def check_auth():
    """若有設定 SECRET_KEY 則驗證 Header"""
    if not SECRET_KEY:
        return True
    return request.headers.get('X-Api-Key') == SECRET_KEY

def get_config(key):
    with get_db() as db:
        row = db.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        return row['value'] if row else None

def set_config(key, value):
    with get_db() as db:
        db.execute("INSERT OR REPLACE INTO config VALUES (?,?)", (key, str(value)))

# ── ESP32 上傳感測資料 ────────────────────────────
@app.route('/api/data', methods=['POST'])
def post_data():
    """
    ESP32 每次從 deep sleep 喚醒後 POST：
    {
      "moisture":   65,       // 土壤濕度 %
      "battery_v":  3.95,     // 電池電壓
      "tank_ok":    1,        // 浮球開關
      "pump_on":    0,        // 本次是否澆水
      "duration_s": 0,        // 若有澆水，持續秒數
      "ml":         0         // 估計水量
    }
    """
    if not check_auth():
        return jsonify({'error': 'unauthorized'}), 401

    d = request.get_json(force=True)
    if not d or 'moisture' not in d:
        return jsonify({'error': 'missing moisture'}), 400

    now = int(time.time())

    with get_db() as db:
        db.execute(
            "INSERT INTO readings (ts, moisture, battery_v, tank_ok, pump_on) VALUES (?,?,?,?,?)",
            (now, int(d['moisture']), d.get('battery_v'), int(d.get('tank_ok', 1)), int(d.get('pump_on', 0)))
        )
        if d.get('pump_on') and d.get('duration_s', 0) > 0:
            db.execute(
                "INSERT INTO water_events (ts, duration_s, ml, trigger) VALUES (?,?,?,?)",
                (now, int(d['duration_s']), d.get('ml'), d.get('trigger', 'auto'))
            )
        # 清掉手動澆水旗標（ESP32 已執行）
        if d.get('pump_on'):
            db.execute("INSERT OR REPLACE INTO config VALUES ('pending_water','0')")

    # 回傳目前設定讓 ESP32 知道
    return jsonify({
        'ok': True,
        'pending_water': get_config('pending_water') == '1',
        'threshold': int(get_config('threshold') or 30)
    })

# ── PWA 取得最新狀態 ─────────────────────────────
@app.route('/api/status', methods=['GET'])
def get_status():
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM readings ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        last_water = db.execute(
            "SELECT ts FROM water_events ORDER BY ts DESC LIMIT 1"
        ).fetchone()

    if not row:
        return jsonify({'error': 'no data yet'}), 404

    now = int(time.time())
    last_watered_ago = (now - last_water['ts']) if last_water else None

    return jsonify({
        'moisture':        row['moisture'],
        'battery_v':       row['battery_v'],
        'tank_ok':         bool(row['tank_ok']),
        'pump_on':         bool(row['pump_on']),
        'last_updated':    row['ts'],
        'last_watered_ago': last_watered_ago,
        'threshold':       int(get_config('threshold') or 30)
    })

# ── PWA 取得濕度歷史 ─────────────────────────────
@app.route('/api/history', methods=['GET'])
def get_history():
    hours = int(request.args.get('hours', 24))
    since = int(time.time()) - hours * 3600

    with get_db() as db:
        rows = db.execute(
            "SELECT ts, moisture FROM readings WHERE ts >= ? ORDER BY ts ASC",
            (since,)
        ).fetchall()

    return jsonify([{'ts': r['ts'], 'moisture': r['moisture']} for r in rows])

# ── PWA 取得澆水記錄 ─────────────────────────────
@app.route('/api/water-events', methods=['GET'])
def get_water_events():
    with get_db() as db:
        rows = db.execute(
            "SELECT * FROM water_events ORDER BY ts DESC LIMIT 20"
        ).fetchall()

    return jsonify([dict(r) for r in rows])

# ── PWA 手動觸發澆水 ─────────────────────────────
@app.route('/api/water', methods=['POST'])
def trigger_water():
    """
    PWA 按下手動澆水按鈕時呼叫。
    設定 pending_water=1，ESP32 下次喚醒時會讀到並執行。
    """
    set_config('pending_water', '1')
    return jsonify({'ok': True, 'message': '指令已排隊，ESP32 下次喚醒時執行'})

# ── ESP32 喚醒時快速查詢指令 ─────────────────────
@app.route('/api/ping', methods=['GET'])
def ping():
    """
    ESP32 可在每次喚醒後先 GET 這個端點，
    若 pending_water=true 則立刻澆水。
    省電設計：比 POST 更輕量。
    """
    return jsonify({
        'pending_water': get_config('pending_water') == '1',
        'threshold':     int(get_config('threshold') or 30)
    })

# ── 設定閾值 ─────────────────────────────────────
@app.route('/api/threshold', methods=['POST'])
def set_threshold():
    d = request.get_json(force=True)
    val = int(d.get('threshold', 30))
    val = max(10, min(80, val))
    set_config('threshold', val)
    return jsonify({'ok': True, 'threshold': val})

# ── 健康檢查（Render.com 需要） ──────────────────
@app.route('/', methods=['GET'])
@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok', 'service': 'SucculentCare API'})

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
