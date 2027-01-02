import os
import json
import re
import subprocess
import time
from datetime import datetime, timezone, timedelta
import requests

# ================= 설정 =================
KMA_API_KEY = os.environ.get("KMA_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
SAFETYDATA_API_KEY = os.environ.get("SAFETYDATA_API_KEY", "")
TARGET_REGIONS = [r.strip() for r in os.environ.get("TARGET_REGIONS", "곡성").split(",") if r.strip()]
SENT_FILE = "sent_alerts.json"
KST = timezone(timedelta(hours=9))


def load_sent():
    if os.path.exists(SENT_FILE):
        try:
            with open(SENT_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_sent(sent_ids):
    with open(SENT_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(sent_ids)[-500:], f, ensure_ascii=False, indent=2)


def commit_sent_alerts():
    committed = False
    try:
        add = subprocess.run(["git", "add", SENT_FILE], check=False)
        if add.returncode != 0:
            print(f"[git] add failed (code={add.returncode})", flush=True)
            subprocess.run(["git", "reset"], check=False)
            return
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode == 0:
            return
        commit = subprocess.run(["git", "commit", "-m", "chore: update sent_alerts.json [skip ci]"], check=False)
        if commit.returncode != 0:
            print(f"[git] commit failed (code={commit.returncode})", flush=True)
            subprocess.run(["git", "reset"], check=False)
            return
        committed = True
        branch = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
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


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("텔레그램 설정이 없어 전송 생략", flush=True)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=15)
        print("텔레그램 응답:", r.status_code, flush=True)
        return r.status_code == 200
    except Exception as e:
        print("텔레그램 전송 실패:", type(e).__name__, flush=True)
        return False


def parse_excluded_regions(t3_text):
    excluded = []
    for m in re.finditer(r"\(([^)]+)\)", t3_text):
        inner = m.group(1)
        for sep in ["·", ","]:
            inner = inner.replace(sep, " ")
        for part in inner.split():
            part = part.strip()
            if part.endswith("제외"):
                part = part[:-2].strip()
            if part:
                excluded.append(part)
    return excluded


def is_target_alert(item):
    full_text = " ".join(str(v) for v in item.values() if v)
    t3 = str(item.get("t3") or "")
    excluded_regions = parse_excluded_regions(t3)
    for region in TARGET_REGIONS:
        if region in full_text:
            return True
    umbrella_groups = ["전남북부서해안", "전남동부남해안", "전남서부남해안", "전남북동부", "전남북서부", "전남남동부", "전남남서부", "전남북부", "전남동부", "전남서부", "전남남부", "전라남도", "전남"]
    if any(g in t3 for g in umbrella_groups):
        if any("곡성" in ex for ex in excluded_regions):
            return False
        return True
    return False


def check_disaster_messages(sent_ids):
    if not SAFETYDATA_API_KEY:
        print("재난문자 API 키가 없어 재난문자 확인 생략", flush=True)
        return
    today = datetime.now(KST).strftime("%Y%m%d")
    url = "https://www.safetydata.go.kr/V2/api/DSSP-IF-00247"
    params = {"serviceKey": SAFETYDATA_API_KEY, "returnType": "json", "pageNo": "1", "numOfRows": "100", "crtDt": today}
    try:
        r = requests.get(url, params=params, timeout=20)
        print("재난문자 API 응답:", r.status_code, flush=True)
        data = r.json()
    except Exception as e:
        print("재난문자 조회 실패:", type(e).__name__, flush=True)
        return
    body = data.get("body") if isinstance(data, dict) else None
    if isinstance(body, dict):
        items = body.get("items") or body.get("item") or []
    elif isinstance(body, list):
        items = body
    else:
        items = []
    if isinstance(items, dict):
        items = [items]
    print(f"재난문자 {len(items)}건 조회됨", flush=True)
    for m in items:
        rcptn = str(m.get("RCPTN_RGN_NM") or "")
        if "곡성군" not in rcptn:
            continue
        msg_id = "disaster_" + str(m.get("SN") or m.get("CRT_DT") or "") + "_" + str(m.get("MSG_CN") or "")[:50]
        if msg_id in sent_ids:
            continue
        message = f"🚨 [재난문자] {m.get('CRT_DT', '')}\n수신지역: {rcptn}\n{m.get('MSG_CN', '')}"
        if send_telegram(message):
            sent_ids.add(msg_id)


def check_once(sent_ids):
    if not KMA_API_KEY:
        raise RuntimeError("KMA_API_KEY 환경변수가 없습니다.")
    before_ids = set(sent_ids)
    try:
        now_kst = datetime.now(KST)
        from_tm_fc = (now_kst - timedelta(days=1)).strftime("%Y%m%d")
        to_tm_fc = now_kst.strftime("%Y%m%d")
        url = "https://apis.data.go.kr/1360000/WthrWrnInfoService/getWthrWrnMsg"
        params = {"serviceKey": KMA_API_KEY, "pageNo": "1", "numOfRows": "50", "dataType": "JSON", "stnId": "156", "fromTmFc": from_tm_fc, "toTmFc": to_tm_fc}
        res = None
        last_error = None
        for attempt in range(3):
            try:
                res = requests.get(url, params=params, timeout=(3, 8))
                print("기상청 API 응답:", res.status_code, flush=True)
                break
            except Exception as e:
                last_error = e
                print(f"기상청 API 호출 실패 ({attempt + 1}/3):", type(e).__name__, flush=True)
                if attempt < 2:
                    time.sleep(3 if attempt == 0 else 6)
        if res is None:
            raise last_error if last_error is not None else RuntimeError("KMA API request failed")
        data = res.json()
        header = data.get("response", {}).get("header", {})
        if str(header.get("resultCode")) not in ("00", "0"):
            print("기상청 API 오류 코드:", header.get("resultCode"), flush=True)
        else:
            body = data.get("response", {}).get("body", {})
            items = body.get("items", {})
            item_list = items.get("item", []) if isinstance(items, dict) else []
            if isinstance(item_list, dict):
                item_list = [item_list]
            print(f"특보 {len(item_list)}건 조회됨", flush=True)
            for item in item_list:
                alert_id = str(item.get("tmFc")) + "_" + str(item.get("title"))
                if alert_id in sent_ids:
                    continue
                if not is_target_alert(item):
                    continue
                title = item.get("title", "기상특보")
                t1 = item.get("t1", "")
                t2 = item.get("t2", "")
                t3 = item.get("t3", "")
                t4 = item.get("t4", "")
                message = f"🌦️ [곡성 기상특보] {title}\n발표시각: {item.get('tmFc', '')}\n{t1}\n{t2}\n해당구역: {t3}\n{t4}"
                if send_telegram(message):
                    sent_ids.add(alert_id)
    except Exception as e:
        print("기상청 확인 실패, 이번 회차 건너뜀:", type(e).__name__, flush=True)
    check_disaster_messages(sent_ids)
    if sent_ids != before_ids:
        save_sent(sent_ids)
        commit_sent_alerts()
    print("완료", flush=True)


def main():
    try:
        loop_minutes = int(os.environ.get("LOOP_MINUTES", "0").strip() or "0")
    except ValueError:
        loop_minutes = 0
    sent_ids = load_sent()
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
