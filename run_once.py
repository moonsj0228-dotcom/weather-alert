import json
import re
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

KMA_API_KEY = os.getenv("KMA_API_KEY", "").strip()
SAFETYDATA_API_KEY = os.getenv("SAFETYDATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TARGET_REGIONS = [
    r.strip()
    for r in os.getenv("TARGET_REGIONS", "곡성군,전라남도").split(",")
    if r.strip()
]

SENT_DB_PATH = Path("sent_alerts.json")
KMA_API_URL = "https://apis.data.go.kr/1360000/WthrWrnInfoService/getPwnStatus"
DISASTER_API_URL = "https://www.safetydata.go.kr/V2/api/DSSP-IF-00247"
KST = ZoneInfo("Asia/Seoul")


def load_sent_ids() -> set[str]:
    if not SENT_DB_PATH.exists():
        return set()
    try:
        data = json.loads(SENT_DB_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data}
        if isinstance(data, dict):
            return {str(x) for x in data.get("sent_ids", [])}
    except Exception:
        pass
    return set()


def save_sent_ids(sent_ids: set[str]) -> None:
    SENT_DB_PATH.write_text(
        json.dumps(sorted(sent_ids), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def commit_sent_alerts() -> None:
    committed = False
    try:
        add = subprocess.run(["git", "add", str(SENT_DB_PATH)], check=False)
        if add.returncode != 0:
            print(f"[git] add failed (code={add.returncode})", flush=True)
            subprocess.run(["git", "reset"], check=False)
            return
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode == 0:
            return
        commit = subprocess.run(
            ["git", "commit", "-m", "chore: update sent_alerts.json [skip ci]"],
            check=False,
        )
        if commit.returncode != 0:
            print(f"[git] commit failed (code={commit.returncode})", flush=True)
            subprocess.run(["git", "reset"], check=False)
            return
        committed = True
        branch = os.getenv("GITHUB_REF_NAME", "main").strip() or "main"
        push = subprocess.run(["git", "push", "origin", f"HEAD:{branch}"], check=False)
        if push.returncode != 0:
            print(f"[git] push failed (code={push.returncode})", flush=True)
            subprocess.run(["git", "reset", "HEAD~1"], check=False)
            return
        print("[git] sent_alerts.json committed and pushed", flush=True)
    except Exception as e:
        print(f"[git] commit/push skipped: {type(e).__name__}", flush=True)
        try:
            if committed:
                subprocess.run(["git", "reset", "HEAD~1"], check=False)
            else:
                subprocess.run(["git", "reset"], check=False)
        except Exception:
            pass


def fetch_alerts() -> list[dict]:
    now = datetime.now(KST)
    from_dt = (now - timedelta(days=1)).strftime("%Y%m%d")
    to_dt = now.strftime("%Y%m%d")
    params = {
        "serviceKey": KMA_API_KEY,
        "pageNo": 1,
        "numOfRows": 100,
        "dataType": "JSON",
        "fromTmFc": from_dt,
        "toTmFc": to_dt,
    }
    delays = [3, 6]
    for attempt in range(3):
        try:
            r = requests.get(KMA_API_URL, params=params, timeout=(3, 8))
            r.raise_for_status()
            data = r.json()
            header = data.get("response", {}).get("header", {})
            result_code = str(header.get("resultCode", ""))
            if result_code not in ("00", "0", ""):
                raise RuntimeError(f"KMA API error {result_code}")
            body = data.get("response", {}).get("body", {})
            items = body.get("items", {})
            if isinstance(items, dict):
                item = items.get("item", [])
            else:
                item = []
            if isinstance(item, dict):
                item = [item]
            return item or []
        except (requests.RequestException, ValueError, RuntimeError):
            if attempt == 2:
                raise
            time.sleep(delays[attempt])
    return []


def fetch_disaster_messages() -> list[dict]:
    if not SAFETYDATA_API_KEY:
        print("[disaster] SAFETYDATA_API_KEY not set, skipping", flush=True)
        return []
    now = datetime.now(KST)
    params = {
        "serviceKey": SAFETYDATA_API_KEY,
        "returnType": "json",
        "pageNo": 1,
        "numOfRows": 100,
        "crtDt": now.strftime("%Y%m%d"),
    }
    try:
        r = requests.get(DISASTER_API_URL, params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"[disaster] fetch failed: {type(e).__name__}", flush=True)
        return []
    items = []
    if isinstance(data, dict):
        body = data.get("body") or data.get("items") or data.get("data") or []
        if isinstance(body, dict):
            items = body.get("items") or body.get("item") or []
        elif isinstance(body, list):
            items = body
    if isinstance(items, dict):
        items = [items]
    print(f"[disaster] fetched {len(items)} messages", flush=True)
    return items


def alert_id(a: dict) -> str:
    return "|".join(str(a.get(k, "")) for k in ("tmFc", "stnId", "title", "t6", "t7"))


def disaster_id(m: dict) -> str:
    return "disaster|" + "|".join(str(m.get(k, "")) for k in ("SN", "CRT_DT", "MSG_CN"))[:200]


def is_target(a: dict) -> bool:
    text = " ".join(str(v) for v in a.values())
    return any(region in text for region in TARGET_REGIONS)


def is_target_disaster(m: dict) -> bool:
    rcptn = str(m.get("RCPTN_RGN_NM", ""))
    return "곡성군" in rcptn


def format_message(a: dict) -> str:
    title = a.get("title") or "기상특보"
    tm_fc = a.get("tmFc", "")
    parts = [f"🌦 {title}"]
    if tm_fc:
        parts.append(f"발표: {tm_fc}")
    for key in ("t1", "t2", "t3", "t4", "t5", "t6", "t7"):
        v = str(a.get(key, "")).strip()
        if v:
            parts.append(v)
    return "\n".join(parts)[:4000]


def format_disaster_message(m: dict) -> str:
    crt_dt = str(m.get("CRT_DT", "")).strip()
    rcptn = str(m.get("RCPTN_RGN_NM", "")).strip()
    msg = str(m.get("MSG_CN", "")).strip()
    parts = ["🚨 재난문자"]
    if crt_dt:
        parts.append(f"발송: {crt_dt}")
    if rcptn:
        parts.append(f"수신지역: {rcptn}")
    if msg:
        parts.append(msg)
    return "\n".join(parts)[:4000]


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=20)
    r.raise_for_status()


def check_once(sent_ids: set[str]) -> int:
    new_ids: list[str] = []
    try:
        alerts = fetch_alerts()
    except Exception as e:
        print(f"[kma] fetch failed, skipping this round: {type(e).__name__}", flush=True)
        alerts = []
    else:
        print(f"Fetched {len(alerts)} alerts", flush=True)
        for a in alerts:
            aid = alert_id(a)
            if aid in sent_ids or aid in new_ids:
                continue
            if not is_target(a):
                continue
            send_telegram(format_message(a))
            new_ids.append(aid)
            print(f"Sent alert: {aid[:80]}", flush=True)
    for m in fetch_disaster_messages():
        if not is_target_disaster(m):
            continue
        mid = disaster_id(m)
        if mid in sent_ids or mid in new_ids:
            continue
        send_telegram(format_disaster_message(m))
        new_ids.append(mid)
        print(f"Sent disaster message: {mid[:80]}", flush=True)
    if new_ids:
        sent_ids.update(new_ids)
        save_sent_ids(sent_ids)
        commit_sent_alerts()
    print(f"Done. New alerts sent: {len(new_ids)}", flush=True)
    return len(new_ids)


def main() -> None:
    try:
        loop_minutes = int(os.getenv("LOOP_MINUTES", "0").strip() or "0")
    except ValueError:
        loop_minutes = 0
    sent_ids = load_sent_ids()
    if loop_minutes <= 0:
        print(f"[check] start {datetime.now(KST).isoformat()}", flush=True)
        check_once(sent_ids)
        return
    start = time.monotonic()
    deadline = start + loop_minutes * 60
    round_no = 0
    while True:
        print(f"[check] round {round_no + 1} start {datetime.now(KST).isoformat()}", flush=True)
        try:
            check_once(sent_ids)
        except Exception as e:
            print(f"[check] round failed: {type(e).__name__}", flush=True)
        round_no += 1
        next_start = start + round_no * 60
        if next_start >= deadline:
            break
        sleep_seconds = next_start - time.monotonic()
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)


if __name__ == "__main__":
    main()
