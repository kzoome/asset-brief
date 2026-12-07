from __future__ import annotations
import os
import asyncio
from google import genai
from google.genai import types
from utils.market import get_asset_type
from config.prompts import SYSTEM_PROMPTS

_client = None

_RETRYABLE_CODES = {429, 500, 503}
_MAX_RETRIES = 5
_RETRY_BASE_DELAY = 5  # seconds (지수 백오프 기준: 5, 10, 20, 40s)
_RETRY_MAX_DELAY = 60  # seconds (상한)


async def _generate_with_retry(gemini_client, **kwargs) -> str:
    """generate_content를 재시도 로직과 함께 호출합니다. (503/429 등 일시적 오류 대응)
    지수 백오프: 5 → 10 → 20 → 40 → 60s (최대 5회 시도)
    """
    last_exc = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            response = await gemini_client.aio.models.generate_content(**kwargs)
            return response.text or ""
        except Exception as e:
            last_exc = e
            msg = str(e)
            is_retryable = any(str(c) in msg for c in _RETRYABLE_CODES)
            if is_retryable and attempt < _MAX_RETRIES:
                wait = min(_RETRY_BASE_DELAY * (2 ** (attempt - 1)), _RETRY_MAX_DELAY)
                print(f"   ⏳ Gemini 일시 오류 (시도 {attempt}/{_MAX_RETRIES}), {wait}초 후 재시도... ({e})")
                await asyncio.sleep(wait)
            else:
                raise
    raise last_exc


def get_gemini_client():
    global _client
    if _client is None:
        google_api_key = os.getenv("GOOGLE_API_KEY")
        if google_api_key:
            _client = genai.Client(api_key=google_api_key)
    return _client


async def summarize_news(ticker: str, name: str, news_data: str) -> str:
    """Gemini API를 이용해 뉴스를 투자자 관점에서 3줄 요약합니다."""
    gemini_client = get_gemini_client()
    if not gemini_client:
        return "⚠️ Google API 설정이 누락되어 뉴스를 요약할 수 없습니다."

    print(f"🧠 [{ticker}] Gemini가 뉴스를 분석 및 요약 중...\n")

    # 자산군에 따른 프롬프트 선택
    asset_type = get_asset_type(ticker)
    system_instruction = SYSTEM_PROMPTS.get(asset_type, SYSTEM_PROMPTS["US_STOCK"])

    if asset_type == "KR_STOCK":
        prompt = f"다음은 '{name}'({ticker})에 대한 오늘자 뉴스들이다. 섹션 구분 없이 핵심 사실 위주로 3줄 이내로 요약해줘. 요약 내용에 기업명이 들어갈 경우 가급적 '{name}'으로 표기해줘.\n{news_data}"
    else:
        prompt = f"다음은 '{name}'({ticker})에 대한 오늘자 뉴스들이다. 이를 분석해서 3줄로 브리핑해줘.\n{news_data}"

    # 모델 호출 (temperature를 낮춰서 할루시네이션을 줄이고 팩트 위주로 생성)
    try:
        return await _generate_with_retry(
            gemini_client,
            model='gemini-2.5-flash',
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.2
            )
        )
    except Exception as e:
        return f"⚠️ Gemini 생성 오류: {e}"


async def summarize_news_short(ticker: str, name: str, news_data: str,
                               change_1d: float, today: str, etf: bool = False) -> str:
    """뉴스에서 핵심 사실 1문장을 빠르게 추출합니다.
    오늘 날짜와 실제 1D 등락률을 함께 넘겨 지난 기사 속 등락을 오늘 일로 쓰지 않게 합니다.
    ETF는 지수·테마와의 연결이 드러나게 쓰도록 ETF 전용 프롬프트를 씁니다.
    gemini-3.5-flash-lite 재시도 소진 시 gemini-3.1-flash-lite로 폴백합니다.
    """
    gemini_client = get_gemini_client()
    if not gemini_client:
        return ""

    asset_type = get_asset_type(ticker)
    short_prompt_key = "ETF_SHORT" if etf else f"{asset_type}_SHORT"
    system_instruction = SYSTEM_PROMPTS.get(short_prompt_key, SYSTEM_PROMPTS["US_STOCK_SHORT"])

    for model in ('gemini-3.5-flash-lite', 'gemini-3.1-flash-lite'):
        try:
            text = await _generate_with_retry(
                gemini_client,
                model=model,
                contents=(
                    f"오늘(KST): {today}\n"
                    f"'{name}'({ticker}) 최근 거래일 등락률: {change_1d:+.1f}% (참고용, 요약에 쓰지 말 것)\n"
                    f"뉴스:\n{news_data}"
                ),
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.1
                )
            )
            text = text.replace('\n', ' ').strip()
            if text.startswith('-'):
                text = text[1:].strip()
            return text
        except Exception as e:
            if model == 'gemini-3.5-flash-lite':
                print(f"⚠️ [{ticker}] gemini-3.5-flash-lite 실패, gemini-3.1-flash-lite로 폴백... ({e})")
            else:
                print(f"⚠️ [{ticker}] 단문 요약 최종 실패: {e}")
    return ""


async def extract_core_trend(ticker: str, brief: str) -> str:
    """개별 종목 브리핑에서 가장 핵심적인 동향 1문장을 추출합니다."""
    gemini_client = get_gemini_client()
    if not gemini_client or not brief or brief == "해당 외신 뉴스가 없습니다." or brief == "현재 유의미한 정보 없음":
        return ""

    try:
        trend = await _generate_with_retry(
            gemini_client,
            model='gemini-2.5-flash',
            contents=f"[{ticker}] 브리핑:\n{brief}",
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPTS.get("EXTRACT_TREND"),
                temperature=0.1
            )
        )
        # 1줄로 정제
        trend = trend.replace('\n', ' ').strip()
        # 하이픈 시작 제거
        if trend.startswith('-'):
            trend = trend[1:].strip()
        return trend
    except Exception as e:
        print(f"⚠️ [{ticker}] 트렌드 추출 오류: {e}")
        return ""


async def extract_etf_queries(ticker: str, name: str, is_kr: bool) -> dict:
    """ETF의 테마/섹터를 파악하여 뉴스 검색 키워드를 생성합니다.

    Returns:
        {"english_query": str, "korean_query": str | None}
        실패 시 ticker/name 기반 기본값 반환.
    """
    gemini_client = get_gemini_client()
    fallback = {
        "english_query": f"{ticker} ETF",
        "korean_query": name if is_kr else None,
    }
    if not gemini_client:
        return fallback

    kr_note = (
        "이 ETF는 한국 거래소에 상장된 ETF입니다. korean_query도 반드시 작성하세요."
        if is_kr else
        "이 ETF는 미국 거래소에 상장된 ETF입니다. korean_query는 null로 하세요."
    )

    prompt = f"""ETF 이름: {name}
티커: {ticker}
{kr_note}

이 ETF가 추종하는 테마·섹터를 파악하고, 오늘자 뉴스 검색에 최적화된 짧고 구체적인 키워드를 만들어줘.
- ETF 자체 이름/티커가 아닌, ETF가 담고 있는 산업·테마의 뉴스를 잡을 수 있어야 해.
- 검색어는 2~4단어 이내로 짧게. "동향", "산업", "현황" 같은 일반 명사는 붙이지 마.
- 뉴스가 실제로 많이 생성되는 핵심 키워드 위주로.

다음 JSON 형식으로만 응답해:
{{
  "english_query": "영문 검색어 (테마/섹터 중심)",
  "korean_query": "한국어 검색어 또는 null"
}}"""

    try:
        import json, re
        text = await _generate_with_retry(
            gemini_client,
            model='gemini-3.5-flash-lite',
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.1),
        )
        text = text.strip()
        # 코드블록 제거
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
        parsed = json.loads(text)
        result = {
            "english_query": parsed.get("english_query") or fallback["english_query"],
            "korean_query": parsed.get("korean_query") or None,
        }
        print(f"   🏷️ ETF 검색어: EN='{result['english_query']}' / KR='{result['korean_query']}'")
        return result
    except Exception as e:
        print(f"   ⚠️ ETF 쿼리 추출 실패 ({ticker}): {e}")
        return fallback


async def generate_global_insight(market_news: str) -> str:
    """최신 시황 뉴스를 종합하여 글로벌 매크로 인사이트를 도출합니다."""
    gemini_client = get_gemini_client()
    if not gemini_client:
        return ""
    if not market_news.strip():
        print("⚠️ 수집된 시황 뉴스가 없어 인사이트 생성을 건너뜁니다.")
        return ""

    model_name = 'gemini-2.5-pro'
    print(f"🧠 전체 시장 인사이트 도출 중... ({model_name} 사용)\n")

    prompt = f"""
    [최근 12시간 시황 뉴스 (US / 국내 / 글로벌)]
    {market_news}

    위 뉴스를 종합해서 오늘의 시장 인사이트를 작성해줘.
    """

    try:
        response_stream = await gemini_client.aio.models.generate_content_stream(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPTS.get("GLOBAL_INSIGHT", "당신은 투자 전문가입니다."),
                temperature=0.3
            )
        )
        full_response = ""
        async for chunk in response_stream:
            if chunk.text:
                full_response += chunk.text
        return full_response or "⚠️ 인사이트를 생성할 수 없습니다."
    except Exception as e:
        print(f"⚠️ Global Insight 생성 오류: {e}")
        # 타임아웃이나 오류 발생 시 Flash 모델로 재시도 (안정성 확보)
        try:
            print("🔄 Flash 모델로 재시도 중...")
            response_stream = await gemini_client.aio.models.generate_content_stream(
                model='gemini-2.5-flash',
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPTS.get("GLOBAL_INSIGHT", "당신은 투자 전문가입니다."),
                    temperature=0.2
                )
            )
            full_response = ""
            async for chunk in response_stream:
                if chunk.text:
                    full_response += chunk.text
            return full_response + "\n(⚠️ Pro 모델 지연으로 Flash 모델 결과가 제공되었습니다.)"
        except Exception as retry_e:
            return f"⚠️ 인사이트 생성 중 최종 오류가 발생했습니다: {retry_e}"
