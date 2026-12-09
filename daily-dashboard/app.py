import json
import os
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
DB_PATH = os.path.join(DATA_DIR, "dashboard.db")

# 개인 계정·좌표·할 일·지라/슬랙 연동 값은 코드가 아니라 설정 파일에서 읽는다.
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

CALENDARS = CONFIG.get("calendars", [])          # [{"label": "회사", "account": "work@example.com"}]
LOCATIONS = CONFIG.get("locations", [])          # [{"label": "집", "coords": "37.5000, 127.0000"}]
MORNING_CALLS = CONFIG.get("morning_calls", [])  # [{"name": "모닝콜", "default_at": "07:00", "path": "scheduled-actions/.../action.md"}]
DEFAULT_TASKS = CONFIG.get("tasks", [])          # [{"id": "t_1", "group": "회사", "title": "할 일", "due": "오늘", "done": false}]

TZ = timezone(timedelta(hours=float(CONFIG.get("timezone_offset_hours", 9))))
CACHE_TTL = int(os.environ.get("CACHE_TTL", str(CONFIG.get("cache_ttl_seconds", 3600))))  # 1 hour

# 지라·슬랙 동기화는 설정의 jira_sync 블록이 있을 때만 동작한다. 없으면 체크리스트는 수동 관리용으로만 쓰인다.
SYNC = CONFIG.get("jira_sync") or {}
ME = SYNC.get("me", "")                          # 지라 티켓 담당자 표기와 같은 이름
TASK_GROUP = SYNC.get("task_group", "회사")       # 동기화된 티켓을 넣을 체크리스트 그룹
PROJECT_KEYS = SYNC.get("project_keys", [])      # ["ABCD"] — 지라 프로젝트 키
DONE_STATUSES = set(SYNC.get("done_statuses", ["완료", "최종검수", "운영"]))
SLACK_USER_ID = SYNC.get("slack_user_id", "")    # "@ you" 대신 멘션으로 표시되는 내 슬랙 ID
SLACK_QUERY = SYNC.get("search_query", "{keys} after:{since}")
SLACK_WINDOW_DAYS = int(SYNC.get("window_days", 2))   # 매시 동기화가 읽는 지메일 범위(일)
STATE_KEEP_DAYS = int(SYNC.get("state_keep_days", 30))  # 지난 티켓 상태를 기억하는 기간(일)


def build_key_pattern(keys):
    if not keys:
        return None
    return "(" + "|".join(re.escape(k) + r"-\d+" for k in keys) + ")"


KEY_ALT = build_key_pattern(PROJECT_KEYS)
RE_KEY = re.compile(KEY_ALT) if KEY_ALT else None
RE_STATUS = re.compile(r"Status: \*([^*]+)\*")
RE_ASSIGNEE = re.compile(r"Assignee: \*([^*]+)\*")
RE_TITLE = re.compile(r"\|" + KEY_ALT + r" ([^\n>]*?)>") if KEY_ALT else None
RE_COMPLETE = re.compile(r"작업이 \*완료\*되었습니다")


def now_local():
    return datetime.now(TZ)


def today_local():
    return now_local().date()


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, grp TEXT, title TEXT, due TEXT, done INTEGER, sort_order INTEGER)"
    )
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")]
    if "sync_done" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN sync_done INTEGER")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jira_state (key TEXT PRIMARY KEY, ts REAL, status TEXT, assignee TEXT, title TEXT, done INTEGER, note TEXT, override_done INTEGER)"
    )
    jcols = [r["name"] for r in conn.execute("PRAGMA table_info(jira_state)")]
    if "note" not in jcols:
        conn.execute("ALTER TABLE jira_state ADD COLUMN note TEXT")
    if "override_done" not in jcols:
        conn.execute("ALTER TABLE jira_state ADD COLUMN override_done INTEGER")
    cnt = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    if cnt == 0:
        for idx, t in enumerate(DEFAULT_TASKS):
            conn.execute(
                "INSERT INTO tasks (id, grp, title, due, done, sync_done, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    t.get("id") or f"seed_{idx}",
                    t.get("group", "개인"),
                    t.get("title", ""),
                    t.get("due", ""),
                    1 if t.get("done") else 0,
                    None,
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


# ---------------------------------------------------------------- calendar / weather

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
    now = now_local()
    today_str = now.strftime("%Y-%m-%d")
    out = []
    for ev in events:
        st = ev.get("start", {})
        en = ev.get("end", {})
        dt = st.get("dateTime") or st.get("date") or ""
        end_dt = en.get("dateTime") or en.get("date") or ""
        # 이미 끝난 일정은 목록에서 뺀다
        if end_dt:
            if len(end_dt) == 10:
                if end_dt <= today_str:
                    continue
            else:
                try:
                    parsed_end = datetime.fromisoformat(end_dt)
                    now_cmp = now if parsed_end.tzinfo else now.replace(tzinfo=None)
                    if parsed_end < now_cmp:
                        continue
                except Exception:
                    pass
        out.append({
            "summary": ev.get("summary", "(제목 없음)"),
            "start": dt,
            "end": end_dt,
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
        name = item.get("name")
        label = item.get("label") or (f"{item.get('default_at', '')} {name or '모닝콜'}").strip()
        rel = item.get("path", "")
        candidates = [] if not rel else ([rel] if os.path.isabs(rel) else [
            os.path.join(os.getcwd(), rel),
            os.path.join(BASE_DIR, rel),
        ])
        p = next((c for c in candidates if os.path.exists(c)), None)
        paused = False
        at_time = item.get("default_at", "")
        exists = p is not None
        if exists:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    head = f.read(600)
                if "paused: true" in head:
                    paused = True
                m = re.search(r'at:\s*"?(\d{2}:\d{2})"?', head)
                if m:
                    at_time = m.group(1)
                if name and at_time:
                    label = f"{at_time} {name}"
            except Exception:
                pass
        items.append({"label": label, "active": exists and not paused})
    return items


# ---------------------------------------------------------------- slack (jira ticket sync)

def slack_search_page(query, count=100, page=1, timeout=8):
    """One slack search page -> {"matches": [...], "pages": n}, or None on failure."""
    res = None
    for _ in range(2):
        try:
            res = subprocess.run(
                ["slack", "search", query, "--sort", "timestamp", "--count", str(count), "--page", str(page)],
                capture_output=True, text=True, timeout=timeout,
            )
            if res.returncode == 0 and res.stdout.strip():
                break
        except Exception:
            res = None
    if res is None or res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        payload = json.loads(res.stdout[res.stdout.find("{"):])
    except Exception:
        return None
    data = payload.get("data") or {}
    pages = int(data.get("page_count") or 1)
    matches = data.get("matches")
    if isinstance(matches, dict):
        saved = data.get("saved_to")
        matches = []
        if saved:
            for cand in (saved, os.path.join("/workspace", saved)):
                try:
                    with open(cand, "r", encoding="utf-8") as f:
                        full = json.load(f)
                    got = (full.get("data") or {}).get("matches")
                    if isinstance(got, list):
                        matches = got
                        break
                except Exception:
                    continue
    if not isinstance(matches, list):
        return None
    return {"matches": matches, "pages": pages}


def slack_search(query, count=100, timeout=8, max_pages=2):
    """All matches from the first pages, or None when the call failed."""
    first = slack_search_page(query, count=count, page=1, timeout=timeout)
    if first is None:
        return None
    out = list(first["matches"])
    for p in range(2, min(first["pages"], max_pages) + 1):
        more = slack_search_page(query, count=count, page=p, timeout=timeout)
        if more is None:
            break
        out.extend(more["matches"])
    return out


def _texts(m):
    out = [m.get("text") or ""]
    for a in (m.get("attachments") or []):
        if isinstance(a, dict):
            out.append(a.get("text") or "")
    return out


def jira_events(messages):
    events = []
    for m in messages:
        try:
            ts = float(m.get("ts") or 0)
        except Exception:
            continue
        for t in _texts(m):
            if not t:
                continue
            km = RE_KEY.search(t)
            if not km:
                continue
            key = km.group(1)
            sm = RE_STATUS.search(t)
            if sm:
                am = RE_ASSIGNEE.search(t)
                tm = RE_TITLE.search(t) if RE_TITLE else None
                events.append((ts, key, "status", {
                    "status": sm.group(1),
                    "assignee": (am.group(1).strip() if am else ""),
                    "title": (tm.group(2).strip() if tm else ""),
                }))
            elif "assigned a Task" in t:
                to_me = "⟶ you" in t or bool(SLACK_USER_ID and f"⟶ <@{SLACK_USER_ID}" in t)
                events.append((ts, key, "assign", {"mine": to_me}))
            elif RE_COMPLETE.search(t):
                events.append((ts, key, "complete", {}))
    events.sort(key=lambda e: e[0])
    return events


def apply_jira_events(conn, events):
    for ts, key, kind, d in events:
        row = conn.execute(
            "SELECT ts, status, assignee, title, done, note, override_done FROM jira_state WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            if kind == "complete":
                continue  # 한 번도 할당된 적 없는 티켓: 내 것이 아니다
            state = {"ts": 0.0, "status": "", "assignee": "", "title": "", "done": 0, "note": "", "override_done": None}
        else:
            state = dict(row)
            if ts < state["ts"]:
                continue
        if kind == "status":
            if d["status"] != state["status"]:
                state["note"] = ""  # 손으로 적은 세부 상태는 이전 컬럼에 대한 것
            state["status"] = d["status"]
            state["assignee"] = d["assignee"]
            state["done"] = 1 if (d["status"] in DONE_STATUSES or (d["assignee"] and d["assignee"] != ME)) else 0
            if d["title"]:
                state["title"] = d["title"]
        elif kind == "assign":
            state["assignee"] = ME if d["mine"] else "다른 담당자"
            state["done"] = 0 if d["mine"] else 1
            if d["mine"] and not state["status"]:
                state["status"] = "개발"
        else:
            state["status"] = "완료"
            state["done"] = 1
        state["ts"] = ts
        if state.get("override_done") is not None:
            state["done"] = state["override_done"]
        conn.execute(
            "INSERT OR REPLACE INTO jira_state (key, ts, status, assignee, title, done, note, override_done) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, state["ts"], state["status"], state["assignee"], state["title"], state["done"],
             state.get("note") or "", state.get("override_done")),
        )


def upsert_synced(conn, item):
    row = conn.execute("SELECT done, sync_done FROM tasks WHERE id = ?", (item["id"],)).fetchone()
    new_done = 1 if item["done"] else 0
    if row is None:
        conn.execute(
            "INSERT INTO tasks (id, grp, title, due, done, sync_done, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item["id"], TASK_GROUP, item["title"], item["due"], new_done, new_done, item["order"]),
        )
        return
    manual = row["sync_done"] is not None and bool(row["done"]) != bool(row["sync_done"])
    done = new_done if (new_done or not manual) else 1
    conn.execute(
        "UPDATE tasks SET grp = ?, title = ?, due = ?, done = ?, sync_done = ?, sort_order = ? WHERE id = ?",
        (TASK_GROUP, item["title"], item["due"], done, new_done, item["order"], item["id"]),
    )


def sync_jira_tasks(conn):
    cutoff = time.time() - STATE_KEEP_DAYS * 86400
    rows = conn.execute(
        "SELECT key, ts, status, assignee, title, done, note, override_done FROM jira_state WHERE ts >= ? ORDER BY ts DESC",
        (cutoff,),
    ).fetchall()
    open_keys = set()
    for r in rows:
        if r["assignee"] != ME:
            continue
        title = f"{r['key']} {r['title']}".strip()
        if r["note"]:
            title += f" ({r['note']})"
        if r["done"]:
            if r["override_done"] and r["note"]:
                # 지라에서 직접 끝난 걸 확인한 티켓은 체크된 채로 남긴다
                upsert_synced(conn, {
                    "id": "jira_" + r["key"],
                    "title": title[:180],
                    "due": r["note"],
                    "done": True,
                    "order": -int(r["ts"]),
                })
            continue
        open_keys.add(r["key"])
        upsert_synced(conn, {
            "id": "jira_" + r["key"],
            "title": title[:180],
            "due": r["note"] or r["status"] or "진행중",
            "done": False,
            "order": -int(r["ts"]),
        })
    # 내 손을 떠난 티켓(완료·재할당)은 열린 목록에서 빠진다
    for r in rows:
        if r["key"] in open_keys:
            continue
        row = conn.execute("SELECT sync_done FROM tasks WHERE id = ?", ("jira_" + r["key"],)).fetchone()
        if row is not None and not row["sync_done"]:
            conn.execute("UPDATE tasks SET done = 1, sync_done = 1 WHERE id = ?", ("jira_" + r["key"],))
    # 오래전에 끝난 티켓은 체크리스트에서 지운다
    conn.execute(
        "DELETE FROM tasks WHERE id LIKE 'jira\\_%' ESCAPE '\\' AND done = 1 AND sync_done = 1 AND sort_order > ?",
        (-int(cutoff),),
    )
    tracked = {r["key"] for r in rows}
    old = [r["key"] for r in rows if r["ts"] < cutoff]
    if old:
        conn.executemany("DELETE FROM jira_state WHERE key = ?", [(k,) for k in old])
    # 추적이 끝난 티켓의 동기화 행도 함께 지운다
    for row in conn.execute("SELECT id FROM tasks WHERE id LIKE 'jira\\_%' ESCAPE '\\'").fetchall():
        if row["id"][5:] not in tracked:
            conn.execute("DELETE FROM tasks WHERE id = ?", (row["id"],))
    # 지금 추적하는 티켓을 그대로 적어 둔 손수 만든 행은 중복이므로 지운다
    for row in conn.execute("SELECT id, title, done FROM tasks WHERE id NOT LIKE 'jira\\_%' ESCAPE '\\'").fetchall():
        keys = set(RE_KEY.findall(row["title"] or "")) if RE_KEY else set()
        if keys & tracked and not row["done"]:
            conn.execute("DELETE FROM tasks WHERE id = ?", (row["id"],))


def sync_slack(conn):
    """지라 알림 채널/DM을 읽어 내게 할당된 티켓을 체크리스트에 반영한다."""
    if not (ME and RE_KEY):
        return
    since = (today_local() - timedelta(days=SLACK_WINDOW_DAYS)).isoformat()
    query = SLACK_QUERY.format(keys=" ".join(PROJECT_KEYS), since=since)
    jira = slack_search(query, 100, 8, 1)
    if jira is None:
        return  # 슬랙에 닿지 못하면 체크리스트에 있던 것을 그대로 둔다
    apply_jira_events(conn, jira_events(jira))
    sync_jira_tasks(conn)
    conn.commit()


# ---------------------------------------------------------------- snapshot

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

    try:
        sync_slack(conn)
    except Exception:
        conn.rollback()

    snapshot = {
        "events": events[:12],
        "weather": weather,
        "morning_calls": read_morning_calls(),
        "synced_at": now_local().strftime("%H:%M"),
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
        refreshed_at=snap.get("synced_at") or now_local().strftime("%H:%M"),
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
        "INSERT INTO tasks (id, grp, title, due, done, sync_done, sort_order) VALUES (?, ?, ?, ?, 0, NULL, ?)",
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
