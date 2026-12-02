import json
import os
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from flask import Flask, jsonify, request

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
DB_PATH = os.path.join(DATA_DIR, "dashboard.db")
CACHE_TTL = int(os.environ.get("CACHE_TTL", "600"))  # 10 minutes

# 개인 계정·좌표·할 일 같은 값은 코드가 아니라 설정 파일에서 읽는다.
#   우선순위: DASHBOARD_CONFIG 환경변수 경로 -> 같은 디렉터리의 config.json -> config.example.json
CONFIG_PATH = os.environ.get("DASHBOARD_CONFIG") or os.path.join(BASE_DIR, "config.json")
EXAMPLE_CONFIG_PATH = os.path.join(BASE_DIR, "config.example.json")


def load_config():
    for path in (CONFIG_PATH, EXAMPLE_CONFIG_PATH):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


CONFIG = load_config()

CALENDARS = CONFIG.get("calendars", [])        # [{"label": "회사", "account": "work@example.com"}]
LOCATIONS = CONFIG.get("locations", [])        # [{"label": "집", "coords": "37.5000, 127.0000"}]
MORNING_CALLS = CONFIG.get("morning_calls", [])  # [{"label": "07:40 모닝콜", "path": "scheduled-actions/.../action.md"}]
DEFAULT_TASKS = CONFIG.get("tasks", [])        # [{"id": "t_1", "group": "업무", "title": "할 일", "due": "오늘", "done": false}]


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, grp TEXT, title TEXT, due TEXT, done INTEGER, sort_order INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
    )
    cnt = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    if cnt == 0:
        for idx, t in enumerate(DEFAULT_TASKS):
            conn.execute(
                "INSERT INTO tasks (id, grp, title, due, done, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    t.get("id") or f"seed_{idx}",
                    t.get("group", "개인"),
                    t.get("title", ""),
                    t.get("due", ""),
                    1 if t.get("done") else 0,
                    idx,
                ),
            )
    conn.commit()
    return conn


def run_cmd(cmd, timeout=4):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0 and res.stdout.strip():
            return json.loads(res.stdout)
    except Exception:
        pass
    return None


def fetch_calendar(account, label="개인"):
    data = run_cmd(
        [
            "gog", "--readonly", "calendar", "events", "primary",
            "--days", "7", "--all-pages", "--results-only",
            "--select", "id,summary,start,end,location",
            "--account", account,
        ],
        timeout=5,
    )
    if not data or not data.get("ok"):
        return []
    events = data.get("data", {}).get("result", [])
    out = []
    for ev in events:
        st = ev.get("start", {})
        dt = st.get("dateTime") or st.get("date") or ""
        out.append({
            "summary": ev.get("summary", "(제목 없음)"),
            "start": dt,
            "location": ev.get("location", ""),
            "source": label,
        })
    return out


def fetch_weather(label, coords):
    data = run_cmd(["weather", coords], timeout=4)
    if not data or not data.get("ok"):
        return None
    d = data.get("data", {})
    now_d = d.get("now", {})
    days = d.get("days", [])
    cond_raw = now_d.get("condition", "")
    cond_map = {
        "Clear": "맑음",
        "Mostly Clear": "대체로 맑음",
        "Partly Cloudy": "구름 조금",
        "Cloudy": "흐림",
        "Mostly Cloudy": "대체로 흐림",
        "Drizzle": "이슬비",
        "Rain": "비",
        "Heavy Rain": "폭우",
        "Snow": "눈",
    }
    cond = cond_map.get(cond_raw, cond_raw)
    hi = days[0].get("high_c") if days else None
    lo = days[0].get("low_c") if days else None
    range_str = f" ({lo}~{hi}°)" if hi is not None and lo is not None else ""
    return {
        "place": label,
        "temp": now_d.get("temperature_c"),
        "condition": cond + range_str,
    }


def read_morning_calls():
    items = []
    for item in MORNING_CALLS:
        label = item.get("label", "모닝콜")
        rel = item.get("path", "")
        candidates = [] if not rel else ([rel] if os.path.isabs(rel) else [
            os.path.join(os.getcwd(), rel),
            os.path.join(BASE_DIR, rel),
        ])
        p = next((c for c in candidates if os.path.exists(c)), None)
        paused = False
        exists = p is not None
        if exists:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    head = f.read(600)
                if "paused: true" in head:
                    paused = True
            except Exception:
                pass
        items.append({"label": label, "active": exists and not paused})
    return items


def get_live_snapshot(force=False):
    conn = get_db()
    now = time.time()
    if not force:
        row = conn.execute("SELECT value, updated_at FROM cache WHERE key = 'snapshot'").fetchone()
        if row and (now - row["updated_at"]) < CACHE_TTL:
            conn.close()
            return json.loads(row["value"])

    with ThreadPoolExecutor(max_workers=max(4, len(CALENDARS) + len(LOCATIONS))) as ex:
        cal_futures = [
            ex.submit(fetch_calendar, c.get("account", ""), c.get("label", "개인"))
            for c in CALENDARS
            if c.get("account")
        ]
        weather_futures = [
            ex.submit(fetch_weather, loc.get("label", ""), loc.get("coords", ""))
            for loc in LOCATIONS
            if loc.get("coords")
        ]
        events = sorted(
            [ev for f in cal_futures for ev in f.result()], key=lambda x: x["start"]
        )
        weather = [w for w in (f.result() for f in weather_futures) if w]

    snapshot = {
        "events": events[:12],
        "weather": weather,
        "morning_calls": read_morning_calls(),
    }
    conn.execute(
        "INSERT OR REPLACE INTO cache (key, value, updated_at) VALUES ('snapshot', ?, ?)",
        (json.dumps(snapshot, ensure_ascii=False), now),
    )
    conn.commit()
    conn.close()
    return snapshot


def read_tasks():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, grp, title, due, done FROM tasks ORDER BY done ASC, sort_order ASC"
    ).fetchall()
    conn.close()
    return [
        {"id": r["id"], "group": r["grp"], "title": r["title"], "due": r["due"], "done": bool(r["done"])}
        for r in rows
    ]


@app.get("/api/load")
def load():
    snap = get_live_snapshot(force=False)
    return jsonify(
        tasks=read_tasks(),
        events=snap["events"],
        weather=snap["weather"],
        morning_calls=snap["morning_calls"],
    )


@app.get("/api/refresh")
def refresh():
    force = request.args.get("force") == "1"
    snap = get_live_snapshot(force=force)
    return jsonify(
        tasks=read_tasks(),
        events=snap["events"],
        weather=snap["weather"],
        morning_calls=snap["morning_calls"],
        refreshed_at=datetime.now().strftime("%H:%M"),
    )


@app.post("/api/tasks/toggle")
def toggle_task():
    body = request.get_json(silent=True) or {}
    tid = body.get("id")
    done = 1 if body.get("done") else 0
    conn = get_db()
    conn.execute("UPDATE tasks SET done = ? WHERE id = ?", (done, tid))
    conn.commit()
    conn.close()
    return jsonify(ok=True, tasks=read_tasks())


@app.post("/api/tasks/add")
def add_task():
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    if not title:
        return jsonify(ok=False), 400
    grp = body.get("group") or "개인"
    due = (body.get("due") or "오늘").strip()
    tid = "u_" + str(int(time.time() * 1000))
    conn = get_db()
    max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM tasks").fetchone()[0]
    conn.execute(
        "INSERT INTO tasks (id, grp, title, due, done, sort_order) VALUES (?, ?, ?, ?, 0, ?)",
        (tid, grp, title, due, max_ord + 1),
    )
    conn.commit()
    conn.close()
    return jsonify(ok=True, tasks=read_tasks())


@app.post("/api/tasks/delete")
def delete_task():
    body = request.get_json(silent=True) or {}
    tid = body.get("id")
    conn = get_db()
    conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    conn.commit()
    conn.close()
    return jsonify(ok=True, tasks=read_tasks())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
