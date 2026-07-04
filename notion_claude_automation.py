#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
녹음기록 자동 분류 파이프라인
Notion "녹음기록 DB"의 상태=신규 레코드를 조회 -> Claude API로 분류/요약 ->
원본 레코드 업데이트 + 해당 프로젝트 페이지에 토글 블록 추가.

실행: python3 notion_claude_automation.py
설정: 같은 폴더의 config.json 파일 필요 (config.json.example 참고)
"""

import json
import logging
import os
import sys
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
LOG_PATH = SCRIPT_DIR / "automation.log"

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-sonnet-4-6"

CLASSIFICATION_PROMPT = """당신은 찰리의 업무 녹음을 분류하고 요약하는 어시스턴트입니다. 아래 텍스트를 읽고
리리맘/미포집/비자(HR BRIDGE)/아이디어 중 하나로 분류하고,
핵심결론/논의내용/액션아이템/미확정사항으로 구조화하세요. 애매하면 '아이디어'로
분류하세요. 반드시 아래 JSON 형식으로만 답하세요, 다른 텍스트 없이:
{"분류":"리리맘|미포집|비자(HR BRIDGE)|아이디어","제목":"짧은 제목","핵심결론":"1-2문장",
"논의내용":["불릿1"],"액션아이템":["할일1"],"미확정사항":["미확정1"]}

출력은 반드시 순수 JSON만이어야 하며, 마크다운 코드블록으로 감싸지 마세요.
JSON 앞뒤에 어떤 텍스트도 붙이지 마세요. 출력은 반드시 중괄호로 시작해서
중괄호로 끝나야 합니다."""

VALID_CATEGORIES = {"리리맘", "미포집", "비자(HR BRIDGE)", "아이디어"}

# ---------------------------------------------------------------------------
# 로깅
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 설정 로드
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """
    설정을 config.json에서 읽되, 환경변수 NOTION_TOKEN / ANTHROPIC_API_KEY가
    있으면 그 값을 우선 사용한다 (GitHub Actions 등 서버 환경용).
    database_id, project_pages 같은 비밀이 아닌 값은 config.json에서 읽는다.
    """
    config: dict = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)

    # 환경변수(GitHub Secrets)가 있으면 config.json 값보다 우선 적용
    if os.environ.get("NOTION_TOKEN"):
        config["notion_token"] = os.environ["NOTION_TOKEN"]
    if os.environ.get("ANTHROPIC_API_KEY"):
        config["anthropic_api_key"] = os.environ["ANTHROPIC_API_KEY"]

    if not config.get("notion_token") or not config.get("anthropic_api_key"):
        log.error(
            "notion_token / anthropic_api_key 가 없습니다. "
            "config.json에 넣거나, NOTION_TOKEN / ANTHROPIC_API_KEY 환경변수를 설정하세요."
        )
        sys.exit(1)
    if not config.get("database_id") or not config.get("project_pages"):
        log.error("database_id / project_pages 설정이 config.json에 없습니다.")
        sys.exit(1)

    return config


# ---------------------------------------------------------------------------
# Notion API 헬퍼
# ---------------------------------------------------------------------------

def notion_headers(notion_token: str) -> dict:
    return {
        "Authorization": f"Bearer {notion_token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def query_new_records(config: dict) -> list:
    """상태=신규 인 레코드를 모두 조회한다."""
    url = f"{NOTION_API_BASE}/databases/{config['database_id']}/query"
    payload = {
        "filter": {
            "property": "상태",
            "select": {"equals": "신규"},
        }
    }
    results = []
    while True:
        resp = requests.post(url, headers=notion_headers(config["notion_token"]), json=payload)
        resp.raise_for_status()
        data = resp.json()
        results.extend(data.get("results", []))
        if data.get("has_more"):
            payload["start_cursor"] = data["next_cursor"]
        else:
            break
    return results


def extract_plain_text_from_rich_text(rich_text_list: list) -> str:
    return "".join(part.get("plain_text", "") for part in rich_text_list)


def get_transcript(page: dict) -> str:
    props = page.get("properties", {})
    field = props.get("전사내용", {})
    rich_text = field.get("rich_text", [])
    text = extract_plain_text_from_rich_text(rich_text)
    return text if text.strip() else "내용 없음"


def get_title(page: dict) -> str:
    props = page.get("properties", {})
    field = props.get("제목", {})
    title_list = field.get("title", [])
    text = extract_plain_text_from_rich_text(title_list)
    return text if text.strip() else "(제목 없음)"


def get_date(page: dict) -> str:
    """'날짜' 속성에서 YYYY-MM-DD 형태의 날짜만 추출. 값이 없으면 빈 문자열."""
    props = page.get("properties", {})
    field = props.get("날짜", {})
    date_obj = field.get("date")
    if not date_obj or not date_obj.get("start"):
        return ""
    # date_obj["start"]는 "2026-07-04" 또는 "2026-07-04T16:09:00.000+09:00" 형태일 수 있음
    return date_obj["start"][:10]


def update_record(config: dict, page_id: str, classification: str, summary: str, status: str = "완료") -> None:
    url = f"{NOTION_API_BASE}/pages/{page_id}"
    payload = {
        "properties": {
            "분류": {"select": {"name": classification}},
            "상태": {"select": {"name": status}},
            "요약": {"rich_text": [{"text": {"content": summary[:2000]}}]},
        }
    }
    resp = requests.patch(url, headers=notion_headers(config["notion_token"]), json=payload)
    resp.raise_for_status()


def mark_as_error(config: dict, page_id: str, error_message: str) -> None:
    """실패 시 상태=처리중 + 요약 필드에 에러 메모 남김."""
    url = f"{NOTION_API_BASE}/pages/{page_id}"
    payload = {
        "properties": {
            "상태": {"select": {"name": "처리중"}},
            "요약": {"rich_text": [{"text": {"content": f"[자동화 오류] {error_message}"[:2000]}}]},
        }
    }
    try:
        resp = requests.patch(url, headers=notion_headers(config["notion_token"]), json=payload)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error("에러 상태 기록 자체도 실패함: %s", e)


def append_toggle_block(config: dict, page_id: str, title: str, parsed: dict) -> None:
    """분류 결과를 프로젝트 페이지에 토글 블록으로 추가한다."""
    url = f"{NOTION_API_BASE}/blocks/{page_id}/children"

    def bullet_children(items: list) -> list:
        return [
            {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {
                    "rich_text": [{"type": "text", "text": {"content": str(item)}}]
                },
            }
            for item in items
        ] or [
            {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": "(없음)"}}]},
            }
        ]

    def heading_and_bullets(label: str, items: list) -> list:
        return [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": label}, "annotations": {"bold": True}}]
                },
            },
            *bullet_children(items),
        ]

    children = [
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {
                "rich_text": [
                    {"type": "text", "text": {"content": "핵심결론: "}, "annotations": {"bold": True}},
                    {"type": "text", "text": {"content": parsed.get("핵심결론", "")}},
                ]
            },
        },
        *heading_and_bullets("논의내용", parsed.get("논의내용", [])),
        *heading_and_bullets("액션아이템", parsed.get("액션아이템", [])),
        *heading_and_bullets("미확정사항", parsed.get("미확정사항", [])),
    ]

    payload = {
        "children": [
            {
                "object": "block",
                "type": "toggle",
                "toggle": {
                    "rich_text": [{"type": "text", "text": {"content": title}}],
                    "children": children,
                },
            }
        ]
    }
    resp = requests.patch(url, headers=notion_headers(config["notion_token"]), json=payload)
    resp.raise_for_status()


# ---------------------------------------------------------------------------
# Claude API 호출
# ---------------------------------------------------------------------------

def classify_with_claude(config: dict, transcript: str) -> dict:
    headers = {
        "x-api-key": config["anthropic_api_key"],
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": 1500,
        "system": CLASSIFICATION_PROMPT,
        "messages": [{"role": "user", "content": transcript}],
    }
    resp = requests.post(ANTHROPIC_API_URL, headers=headers, json=payload)
    resp.raise_for_status()
    data = resp.json()

    text_blocks = [block["text"] for block in data.get("content", []) if block.get("type") == "text"]
    raw_text = "".join(text_blocks).strip()

    # 혹시 마크다운 코드블록으로 감싸져 오면 제거 (프롬프트로 금지했지만 방어적으로 처리)
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.lower().startswith("json"):
            raw_text = raw_text[4:].strip()

    parsed = json.loads(raw_text)

    if parsed.get("분류") not in VALID_CATEGORIES:
        log.warning("분류값이 유효하지 않아 '아이디어'로 대체: %r", parsed.get("분류"))
        parsed["분류"] = "아이디어"

    return parsed


# ---------------------------------------------------------------------------
# 메인 파이프라인
# ---------------------------------------------------------------------------

def process_record(config: dict, page: dict) -> None:
    page_id = page["id"]
    title = get_title(page)
    date_str = get_date(page)
    transcript = get_transcript(page)

    log.info("처리 시작: %s (%s)", title, page_id)

    try:
        parsed = classify_with_claude(config, transcript)
    except Exception as e:
        log.error("[%s] Claude 분류 실패: %s", title, e)
        mark_as_error(config, page_id, f"Claude 분류 실패: {e}")
        return

    classification = parsed["분류"]
    summary = parsed.get("핵심결론", "")

    try:
        update_record(config, page_id, classification, summary)
    except Exception as e:
        log.error("[%s] Notion 레코드 업데이트 실패: %s", title, e)
        mark_as_error(config, page_id, f"레코드 업데이트 실패: {e}")
        return

    project_page_id = config["project_pages"].get(classification)
    if not project_page_id:
        log.error("[%s] '%s'에 해당하는 프로젝트 페이지 ID가 config에 없음", title, classification)
        mark_as_error(config, page_id, f"'{classification}' 프로젝트 페이지 ID 없음")
        return

    toggle_title = parsed.get("제목", title)
    if date_str:
        toggle_title = f"[{date_str}] {toggle_title}"

    try:
        append_toggle_block(config, project_page_id, toggle_title, parsed)
    except Exception as e:
        log.error("[%s] 프로젝트 페이지에 토글 블록 추가 실패: %s", title, e)
        mark_as_error(config, page_id, f"토글 블록 추가 실패: {e}")
        return

    log.info("완료: %s -> 분류=%s", title, classification)


def main() -> None:
    config = load_config()
    log.info("=== 자동화 시작 ===")

    try:
        records = query_new_records(config)
    except Exception as e:
        log.error("Notion DB 조회 실패: %s", e)
        sys.exit(1)

    if not records:
        log.info("처리할 '상태=신규' 레코드가 없습니다.")
        return

    log.info("처리할 레코드 %d건 발견", len(records))

    for page in records:
        process_record(config, page)

    log.info("=== 자동화 종료 ===")


if __name__ == "__main__":
    main()