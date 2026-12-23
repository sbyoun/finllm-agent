"""외국어 질문에 대한 답에 한글이 남았을 때만 그 조각을 질문 언어로 옮긴다.

프롬프트 규칙만으로는 종목명·면책 문구·리서치 글 제목이 한글로 남는 일이 있었다(2026-12-23 포르투갈어 사용자).
규칙으로 검사해서 해당할 때만 LLM 을 한 번 더 부른다. 답 전체를 다시 쓰게 하지 않고 한글 조각만 뽑아
번역을 받아 제자리에 바꿔 넣으므로 숫자·링크·표 구조는 바뀌지 않는다.
"""

from __future__ import annotations

import json
import re
from typing import Any

_HANGUL = re.compile(r"[가-힣]")
# 한글 낱말이 공백·가운뎃점·쉼표로 이어진 덩어리. 숫자·영문·표 구분선에서 끊는다.
_SEGMENT = re.compile(r"[가-힣]+(?:[ ·,]+[가-힣]+)*")
_URL = re.compile(r"\]\((?:https?:)?[^)\s]*\)|https?://[^\s)]+")
_CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_WORD = re.compile(r"[^\W\d_]{2,}", re.UNICODE)

MAX_SEGMENTS = 120


def is_foreign_question(question: str) -> bool:
    """한국어가 아닌 문장으로 물었는가. 'NVDA', 'samsung electronics' 같은 짧은 검색어는 한국어 사용자로 본다."""
    q = question or ""
    if _HANGUL.search(q):
        return False
    return len(_WORD.findall(_CJK.sub(" ", q))) >= 3 or len(_CJK.findall(q)) >= 6


def _mask_urls(text: str) -> tuple[str, list[str]]:
    urls: list[str] = []

    def keep(m: re.Match[str]) -> str:
        urls.append(m.group(0))
        return f"\x00{len(urls) - 1}\x00"

    return _URL.sub(keep, text), urls


def _unmask(text: str, urls: list[str]) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: urls[int(m.group(1))], text)


def hangul_segments(answer: str) -> list[str]:
    masked, _ = _mask_urls(answer or "")
    seen: dict[str, None] = {}
    for m in _SEGMENT.finditer(masked):
        seen.setdefault(m.group(0), None)
    return list(seen)


def mostly_korean(answer: str) -> bool:
    """답 자체가 한국어로 쓰였는가(글자의 절반 이상이 한글). 조각 바꾸기로는 못 고치므로 건드리지 않는다."""
    masked, _ = _mask_urls(answer or "")
    letters = [c for c in masked if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if "가" <= c <= "힣") / len(letters) >= 0.5


def _parse_list(text: str) -> list[Any] | None:
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m:
        return None
    try:
        value = json.loads(m.group(0))
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def translate_leftover_korean(llm: Any, *, question: str, answer: str) -> tuple[str, str]:
    """(답, 기록용 한 줄). 해당 없거나 번역이 어긋나면 원문을 그대로 돌려준다."""
    if not answer or not is_foreign_question(question):
        return answer, ""
    segments = hangul_segments(answer)
    if not segments:
        return answer, ""
    if mostly_korean(answer):
        return answer, "answer-language:skipped:korean-answer"
    if len(segments) > MAX_SEGMENTS:
        return answer, f"answer-language:skipped:too-many-segments:{len(segments)}"

    prompt = (
        "The user asked in a non-Korean language, but the answer below still contains Korean fragments.\n"
        "Translate each fragment into the language of the user's question, as it should read in that spot of the answer.\n"
        "- Company names: the common English name (현대모비스 → Hyundai Mobis, 삼성전자 → Samsung Electronics, 한국거래소 → Korea Exchange); romanize if unknown.\n"
        "- Units keep their size: 억 = 100 million, 조 = trillion, 백만 = million, 원 = KRW, 주 = shares, 배 = x. Never change a number.\n"
        "- No Korean characters in the output. Translate only; add nothing.\n"
        f"Return ONLY a JSON array of {len(segments)} strings, same order as the fragments.\n\n"
        f"User question:\n{question}\n\n"
        f"Answer (context only):\n{answer[:12000]}\n\n"
        f"Fragments:\n{json.dumps(segments, ensure_ascii=False)}"
    )
    try:
        response = llm.completion(
            messages=[
                {"role": "system", "content": "You translate Korean fragments inside a financial answer. Output JSON only."},
                {"role": "user", "content": prompt},
            ],
            tools=None,
        )
    except Exception as exc:  # 번역 실패로 답을 잃지 않는다
        return answer, f"answer-language:error:{type(exc).__name__}"

    translated = _parse_list(response.message.content)
    if translated is None or len(translated) != len(segments):
        return answer, f"answer-language:skipped:bad-response:{len(segments)}"

    mapping: dict[str, str] = {}
    for src, dst in zip(segments, translated):
        if isinstance(dst, str) and dst.strip() and not _HANGUL.search(dst):
            mapping[src] = dst.strip()

    masked, urls = _mask_urls(answer)
    fixed = _SEGMENT.sub(lambda m: mapping.get(m.group(0), m.group(0)), masked)
    return _unmask(fixed, urls), f"answer-language:translated:{len(mapping)}/{len(segments)}"
