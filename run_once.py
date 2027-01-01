import json
import re
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

KMA_API_KEY = os.getenv("KMA_API_KEY", "").strip()
SAFETYDATA_API_KEY    =    os.getenv("SAFETYDATA_API_KEY",    "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TARGET_REGIONS = [
    r.strip()
    for r in os.getenv("TARGET_REGIONS", "곡성").split(",")
    if r.strip()
]

SENT_DB_PATH = Path("sent_alerts.json")
KMA_API_URL = "https://apis.data.go.kr/1360000/WthrWrnInfoService/getWthrWrnMsg"
DISASTER_API_URL    =    "https://www.safetydata.go.kr/V2/api/DSSP-IF-00247"
KST = ZoneInfo("Asia/Seoul")


def load_sent_ids() -> set[str]:
    if not SENT_DB_PATH.exists():
        return set()
    try:
        data = json.loads(SENT_DB_PATH.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except Exception:
        return set()


def save_sent_ids(sent_ids: set[str]) -> None:
    SENT_DB_PATH.write_text(
        json.dumps(sorted(sent_ids)[-500:], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def send_telegram(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID가 설정되지 않았습니다."
        )
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    r = requests.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    if not r.ok:
        raise RuntimeError(f"텔레그램 발송 실패 ({r.status_code})")
    return True


def extract_region_lines(text: str, regions: list[str]) -> list[str]:
    """줄 단위로 쪼개서 대상 지역(곡성)이 포함된 줄만 추출"""
    if not text:
        return []
    lines = [
        line.strip()
        for line in text.replace("\r\n", "\n").split("\n")
        if line.strip()
    ]
    result    =    []
    for    line    in    lines:
        excluded_parts = []
        cleaned = line
        while True:
            groups = []
            stack = []
            for index, char in enumerate(cleaned):
                if char == "(":
                    stack.append(index)
                elif char == ")" and stack:
                    groups.append((stack.pop(), index))
            exclusion = None
            for start, end in sorted(groups):
                content = cleaned[start + 1:end]
                depth = 0
               
                top_chars = []
                for char in content:
                    if char == "(":
                        depth += 1
                    elif char == ")":
                        depth -= 1
                    elif depth == 0:
                        top_chars.append(char)
                if "제외" in "".join(top_chars):
                    exclusion = (start, end, content)
                    break
            if exclusion is None:
                break
            excluded_parts.append(exclusion[2])
            cleaned = cleaned[:exclusion[0]] + cleaned[exclusion[1] + 1:]
        excluded_text = " ".join(excluded_parts)
        cleaned = cleaned.strip()
        if    any(r    in    cleaned    for    r    in    regions) or (re.search(r"전남광주통합시(?!\s*\()", cleaned) and not any(r in excluded_text for r in regions)):
            result.append(line)
    return    result


def main() -> None:
    if not KMA_API_KEY:
        raise RuntimeError("KMA_API_KEY를 GitHub Secrets에 등록해 주세요.")

    now_kst = datetime.now(KST)
    params = {
        "serviceKey": KMA_API_KEY,
        "pageNo": "1",
        "numOfRows": "20",
        "dataType": "JSON",
        "stnId": "156",
        "fromTmFc": (now_kst - timedelta(days=1)).strftime("%Y%m%d"),
        "toTmFc": now_kst.strftime("%Y%m%d"),
    }

    res = None
    last_err = None
    for attempt in range(1, 6):
        try:
            res = requests.get(KMA_API_URL, params=params, timeout=(5,15))
            res.raise_for_status()
            break
        except requests.RequestException as exc:
            last_err = exc
            if attempt < 5:
                time.sleep((5,10,20,30)[attempt-1])

    if res is None:
        raise RuntimeError(f"기상청 API 연결 실패 (5회 재시도): {type(last_err).__name__}")

    try:
        data = res.json()
    except ValueError as exc:
        raise RuntimeError(f"기상청 JSON 파싱 실패: {res.status_code}") from exc

    header = data.get("response", {}).get("header", {})
    code = header.get("resultCode")
    if code == "03":
       items    =    []
    if    code    not    in    ("00",    "03"):
        raise RuntimeError(f"기상청 API 오류 ({code}): {header.get('resultMsg')}")

    items = (
        data.get("response", {})
        .get("body", {})
        .get("items", {})
        .get("item", [])
    )
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        items = []

    items.sort(key=lambda x: (str(x.get("tmFc", "")), str(x.get("tmSeq", ""))))

    sent_ids = load_sent_ids()
    for item in items:
        tm_fc = str(item.get("tmFc", "")).strip()
        tm_seq = str(item.get("tmSeq", "")).strip()
        title = str(item.get("t1", "")).strip()
        area = str(item.get("t2", "")).strip()
        summary = str(item.get("t6", "")).strip()

        alert_id = f"{tm_fc}_{tm_seq}"
        if alert_id in sent_ids:
            continue

        area_lines = extract_region_lines(area, TARGET_REGIONS)
        summary_lines = extract_region_lines(summary, TARGET_REGIONS)

        if not area_lines and not summary_lines:
            continue

        msg_lines = [
            f"🚨 [기상특보] {', '.join(TARGET_REGIONS)}",
            f"• 제목: {title or '기상특보 통보'}",
            f"• 시각: {tm_fc} (제{tm_seq}호)",
        ]
        if area_lines:
            msg_lines.append("• 해당 구역:")
            msg_lines.extend([f"  - {line}" for line in area_lines])
        if summary_lines:
            msg_lines.append("• 해당 현황:")
            msg_lines.extend([f"  - {line}" for line in summary_lines])

        if send_telegram("\n".join(msg_lines)):
            sent_ids.add(alert_id)

    check_disaster_messages(sent_ids)
    save_sent_ids(sent_ids)

def extract_disaster_items(data):
    """응답 구조가 달라도 항목 목록을 방어적으로 추출한다."""
    if isinstance(data, list):
        dict_items = [item for item in data if isinstance(item, dict)]
        if any("SN" in item or "MSG_CN" in item for item in dict_items):
            return dict_items
        for item in data:
            extracted = extract_disaster_items(item)
            if extracted:
                return extracted
        return []
    if isinstance(data, dict):
        if "SN" in data or "MSG_CN" in data:
            return [data]
        for key in ("body", "items", "item", "data", "result", "results", "list", "rows"):
            if key in data:
                extracted = extract_disaster_items(data[key])
                if extracted:
                    return extracted
        for value in data.values():
            if isinstance(value, (dict, list)):
                extracted = extract_disaster_items(value)
                if extracted:
                    return extracted
    return []


def check_disaster_messages(sent_ids):
    if not SAFETYDATA_API_KEY:
        print("SAFETYDATA_API_KEY not set; skipping disaster message check.")
        return
    params = {
        "serviceKey": SAFETYDATA_API_KEY,
        "pageNo": 1,
        "numOfRows": 100,
        "returnType": "json",
        "crtDt": datetime.now(KST).strftime("%Y%m%d"),
    }
    data = None
    for attempt in range(3):
        try:
            res = requests.get(DISASTER_API_URL, params=params, timeout=(5, 15))
            res.raise_for_status()
            data = res.json()
            break
        except Exception as exc:
            # URL·키·응답 본문이 노출되지 않도록 오류 종류만 기록
            print(f"재난문자 API 오류 (시도 {attempt + 1}/3): {type(exc).__name__}")
            if attempt < 2:
                time.sleep([5, 10][attempt])
    if data is None:
        return
    try:
        items = extract_disaster_items(data)
    except Exception as exc:
        print(f"재난문자 응답 파싱 오류: {type(exc).__name__}")
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        region = str(item.get("RCPTN_RGN_NM") or "")
        if not any(target in region for target in TARGET_REGIONS):
            continue
        sn = str(item.get("SN") or "").strip()
        if not sn:
            continue
        alert_id = f"sms_{sn}"
        if alert_id in sent_ids:
            continue
        step = str(item.get("EMRG_STEP_NM") or "").strip()
        disaster_type = str(item.get("DST_SE_NM") or "").strip()
        sent_at = str(item.get("CRT_DT") or "").strip()
        message_text = str(item.get("MSG_CN") or "").strip()
        text = (
            "📩 [재난문자] 곡성\n"
            f"단계/유형: {step} / {disaster_type}\n"
            f"발송시각: {sent_at}\n\n"
            f"{message_text}"
        )
        try:
            sent = send_telegram(text)
        except Exception as exc:
            print(f"재난문자 전송 오류: {type(exc).__name__}")
            continue
        if sent:
            sent_ids.add(alert_id)
            print(f"재난문자 전송: {alert_id}")


if __name__ == "__main__":
    main()
