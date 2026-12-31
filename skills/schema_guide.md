# Schema Guide

DB 질문이면 이 문서를 기준으로 SQL을 작성한다.

## 규칙

- `stocks`를 종목 식별의 앵커 테이블로 사용. `stock_id`는 `stocks.id`를 통해 얻는다.
- 문서에 없는 컬럼은 존재한다고 추정하지 않는다.
- 핵심 metric이 스키마에 없으면 SQL보다 `search_news` 또는 unavailable 안내가 우선.
- proxy metric 대체 금지: `market_cap ≠ close*volume`, `market share ≠ 매출순위`.
- 넓은 표현은 다의적으로 본다: 실적→매출/영업이익/순이익, 밸류→PER/PBR/EV_EBITDA, 수급→순매수.
- 구현 불가능한 조건은 조용히 약화하지 말고 explicitly unavailable.
- 같은 목표의 SQL은 **최대 3회**까지만 시도 (에러·빈 결과 모두 포함). 3회 후에도 결과 없으면 "현재 데이터로는 해당 조건을 조회할 수 없다"고 즉시 안내하고 멈춘다. 다른 account_id·다른 JOIN으로 우회 시도하지 않는다.
- 성공한 동일 SQL 반복 실행 금지.
- `낮은/높은/상위/하위` → SQL의 `where` 또는 `order by`에 반영.
- Oracle: `;` 금지, `LIMIT` 금지 → `FETCH FIRST N ROWS ONLY`, `"date"` 쌍따옴표 필수, 날짜는 `TO_DATE('YYYY-MM-DD','YYYY-MM-DD')`.
- Oracle 집계 함수 규칙: SELECT에 `MAX/MIN/SUM/COUNT/AVG` 같은 집계 함수와 일반 컬럼을 함께 쓸 때 반드시 일반 컬럼을 `GROUP BY`에 포함해야 한다. 누락하면 `ORA-00937: not a single-group group function` 에러. 집계 결과를 단일 스칼라 값으로 쓰려면 서브쿼리나 CTE로 분리할 것. 예: `CROSS JOIN (SELECT MAX(close) as bm_close FROM benchmark_daily_prices WHERE ...) bm`.

## 데이터 커버리지

| 테이블 | 시작 | 백테스트 |
|---|---|---|
| daily_prices | 2009-12-31 | ✅ 장기 |
| financial_statements | 2004-Q1 | ✅ 장기 |
| benchmark_daily_prices | 2009-12-31 | ✅ |
| kr_short_sale_daily | 2024-01-02 | ⚠️ ~2년 |
| kr_loan_daily | 2024-01-02 | ⚠️ ~2년 |
| kr_market_investor_daily | 2024-12-16 | ⚠️ ~1년 |
| kr_program_trade_daily | 2025-07-03 | ⚠️ ~9개월 |
| kr_market_program_daily | 2025-06-30 | ⚠️ ~9개월 |
| kr_investor_trade_daily | 2026-01-23 | ❌ ~2개월 |
| kr_stock_snapshots | 2026-03-09 | ❌ 스크리닝 전용 |
| kr_consensus_naver / kr_consensus_kis | 2026-10-29 | ❌ 추정치 이력은 이 날짜부터 |

백테스트 시 사용 테이블의 시작일 확인 필수. 기간 부족 시 사용자에게 안내.

## 테이블 스키마

### stocks
cols: id | ticker | name | country | market | instrument_type | delisted_at
용도: 종목 식별 앵커. 가격/재무 조인 전 반드시 stocks에서 대상 확인.
`delisted_at`: 상장폐지·합병일. **스크리닝·추천·순위에는 `delisted_at IS NULL` 필수** (없으면 폐지된 종목이 마지막 시세로 섞인다).
`instrument_type`: `stock`(주식) | `etf`(ETF). 한국 ETF 유니버스는 `country='KR' AND instrument_type='etf'` (1088종목). 주식만 원하면 `instrument_type='stock'` 필수. 미국은 현재 `instrument_type='stock'`만 싱크됨(sp1500 고정) — 미국 ETF는 `us_stock_snapshots` 참조.
`market`(KR): KOSPI / KOSDAQ / KONEX / KRX / KOSDAQ GLOBAL. 한국 거래소 구분은 이 컬럼 사용.

### daily_prices
cols: stock_id | "date" | open | high | low | close | volume
join: stock_id → stocks.id
**없는 컬럼**: price_change_pct, pbr, per, market_cap, roe, dividend_yield, trading_date
등락률 → LAG 패턴으로 직접 계산. 기간비교 → 종목별 nearest date ≤ target.

### benchmark_daily_prices
cols: symbol | "date" | open | high | low | close | volume
symbols: KS11(KOSPI), SPY(S&P500), QQQ(NASDAQ100). stock_id 없이 symbol로 필터.

### financial_statements (long table)
cols: stock_id | account_id | year | quarter | accounting_date | value
규칙: wide table 아님. account_id는 아래 목록에서만 선택. fuzzy 검색 금지. latest period는 ROW_NUMBER로. **기간 조건 없이 MAX/SUM(value) 로 묶지 않는다** — 과거 전체의 최댓값이 나온다(실행 전에 막힌다).
미국 값은 전부 **한 분기 값**이다(EPS·DPS·매출·이익). 연간·배당수익률·PER 은 최근 4개 분기 합으로 구한다.

### financial_accounts
cols: id | account_name | account_type | created_at
주의: `name` 컬럼 없음, 반드시 `account_name` 사용.

### kr_investor_trade_daily
cols: stock_id | "date" | foreign_net_qty/value | personal_net_qty/value | institution_net_qty/value | etc_corp_net_qty/value | securities_net_value | investment_trust_net_value | private_equity_fund_net_value | close | volume | price_change_pct
*_value 단위: 백만원. 수급은 반드시 이 테이블 조회.
**기타법인(etc_corp_net_value)도 같이 조회한다.** 개인+외국인+기관+기타법인 합은 거의 0 이다. 기타법인 순매수가 개인·외국인·기관 중 하나와 비슷하거나 더 크면(예: 자사주 매입, 계열사·지주사 매수) 표에 기타법인 열을 넣고, 본문에서도 "누가 샀는지"를 말한다. 세 주체가 모두 순매도로 보이는데 기타법인을 빼면 틀린 인상을 준다.

### kr_program_trade_daily
cols: stock_id | "date" | program_buy/sell/net_qty/value | program_net_qty/value_change | close | volume | price_change_pct
*_value 단위: **원**(백만원 아님). 예: 삼성전자 2026-11-11 program_net_value = 488,053,168,900 = 약 4,881억 원. 억 원으로 보이려면 /1e8.

### kr_market_investor_daily
cols: market_code | "date" | foreign_net_qty/value | personal_net_value | institution_net_value | close | price_change_pct
*_value 단위: 백만원. 종목별 수급 → kr_investor_trade_daily.

**⚠ 수급 날짜 규칙**: 수급 테이블(kr_investor_trade_daily, kr_program_trade_daily, kr_market_investor_daily, kr_market_program_daily)은 **T+1 지연**으로 당일 데이터가 없을 수 있다. 절대 SYSDATE/CURRENT_DATE/오늘·어제 날짜를 하드코딩하지 말 것. 반드시 `(SELECT MAX("date") FROM 해당테이블)` 서브쿼리로 최신 날짜를 동적으로 참조한다.

**⚠ 벤치마크 날짜 규칙**: `daily_prices`와 `benchmark_daily_prices`는 거래일이 다를 수 있다(공휴일, 수집 시차 등). 초과수익·벤치마크 비교 쿼리에서 시작/종료 날짜를 `daily_prices`에서 뽑아 `benchmark_daily_prices`에 exact match하면 해당 날짜에 데이터가 없어 **NULL**이 된다. 반드시 기준 날짜를 `benchmark_daily_prices`에서 추출하거나, exact date가 없을 때 `(SELECT MAX("date") FROM benchmark_daily_prices WHERE symbol='KS11' AND "date" <= :target_date)` 패턴으로 가장 가까운 날짜를 사용할 것.

### kr_market_program_daily
cols: market_code | "date" | whole/arbitrage/nonarbitrage_net_value/qty
*_value 단위: 백만원.

### stock_sectors
cols: stock_id | sector | sector_group | source | asof_date

### kr_loan_daily
cols: stock_id | "date" | new_loan_qty | redeem_qty | remaining_qty | remaining_amount(백만원) | remaining_qty_change

### kr_short_sale_daily
cols: stock_id | "date" | short_sale_qty/value | short_sale_volume_ratio | cumulative_short_sale_qty/value | short_sale_value_ratio
*_value 단위: **원**(백만원 아님). 예: 삼성전자 2026-11-11 short_sale_value = 113,031,338,700 = 약 1,130억 원(= 공매도 수량 564,013주 × 종가). 억 원으로 보이려면 /1e8.

### kr_stock_snapshots
cols: "date" | ticker | name | market | market_cap(**억원**, 백만원 아님) | listed_shares | kospi200_sector | kospi100 | kospi50 | krx300 | kosdaq150 | market_cap_size | preferred | group_code
join: ticker → stocks.ticker. KOSPI200 편입 = kospi200_sector <> '0'. 데이터 시작: 2026-03-09.
market_cap 예: 삼성전자 약 13,000,000 = 1,300조 원. **시총 5,000억 원 이상 → `market_cap >= 5000`, 1조 원 이상 → `>= 10000`.** (2026-11-10 단위를 백만원으로 착각해 `>= 500000`(=50조)으로 걸러 저평가 스크리닝이 0행이 됨)
`group_code`: ST(주식) | EF(ETF, 1088) | EN(ETN) | RT(리츠) 등. ETF만 필요하면 `stocks.instrument_type='etf'` 쪽이 더 간단.

### kr_consensus_naver_current / kr_consensus_naver (증권사 추정치 평균 = 컨센서스)
- 열: code(=stocks.ticker) | ptype('annual'|'quarter') | period('YYYYMM') | is_consensus(1=추정치 평균, 0=확정 실적) | account | value | valid_from (+ 이력 테이블은 valid_to)
- account 와 단위: 매출액·영업이익·당기순이익(억원) | EPS·BPS·주당배당금(원) | PER·PBR(배) | ROE·영업이익률·순이익률(%)
- 범위: 추정치는 연간 올해(예: period='202612') 약 700종목, 분기는 다음 분기 약 650종목. 내년 추정은 없음(→ kr_consensus_kis_current). 행이 없으면 추정치 없는 종목.
- `_current` 는 지금 유효한 값만. 이력 테이블로 특정일 기준 조회: `valid_from <= DATE '2026-11-15' AND (valid_to IS NULL OR valid_to > DATE '2026-11-15')`. 추정치 상향·하향 추이는 이력에서. 수집 시작 2026-10-29.
```sql
-- 종목들의 올해 추정 실적과 선행 PER
SELECT s.name, c.account, c.value, c.valid_from
FROM kr_consensus_naver_current c JOIN stocks s ON s.ticker = c.code AND s.country = 'KR'
WHERE c.code IN ('095610','319660') AND c.ptype = 'annual' AND c.is_consensus = 1
  AND c.account IN ('매출액','영업이익','당기순이익','EPS','PER')
ORDER BY s.name, c.account
```

### kr_consensus_kis_current (단일 증권사 추정, 약 180종목)
- 열: code | block | row_no | period('2025.12' 확정, '2026.12E'·'2027.12E' 추정) | value | analyst | est_date(YYYYMMDD) | rcmd(투자의견)
- **내년(2027) 추정은 여기만 있다.** 한 증권사의 추정이므로 "컨센서스" 라고 부르지 않고 "단일 증권사 추정" 이라고 쓴다. 증권사 이름과 analyst 는 답변에 쓰지 않는다.
- 확인된 행만 사용: block='output2' → row_no 0 매출액(억원), 2 영업이익(억원), 4 순이익(억원), 1·3·5 는 각 증가율×10(%). block='output3' → row_no 1 EPS×10(원), 3 PER×10(배), 5 ROE×10(%), 6 부채비율×10(%). 그 밖의 행은 의미 미확인 — 쓰지 말 것.
```sql
SELECT s.name, k.period, MAX(CASE WHEN k.block='output2' AND k.row_no=0 THEN k.value END) AS revenue_억원,
       MAX(CASE WHEN k.block='output2' AND k.row_no=2 THEN k.value END) AS op_income_억원,
       MAX(CASE WHEN k.block='output2' AND k.row_no=4 THEN k.value END) AS net_income_억원,
       MAX(CASE WHEN k.block='output3' AND k.row_no=1 THEN k.value END) / 10 AS eps_원,
       MAX(k.analyst) AS analyst, MAX(k.est_date) AS est_date, MAX(k.rcmd) AS rcmd
FROM kr_consensus_kis_current k JOIN stocks s ON s.ticker = k.code AND s.country = 'KR'
WHERE k.code = '005930' AND k.period IN ('2026.12E','2027.12E')
GROUP BY s.name, k.period ORDER BY k.period
```

### 추정치 질문 규칙
- "내년 실적", "예상 매출·영업이익", "선행 PER", "컨센서스", "전망치" → 먼저 위 두 테이블을 조회한다.
- "내년"(다음 해)을 물으면 컨센서스(올해 연간)와 함께 kr_consensus_kis_current 의 다음 해 추정(예: '2027.12E')도 같은 턴에 조회한다. 있는 종목은 내년 숫자를 같이 보여 주고, 없는 종목은 "내년 추정 없음" 이라고 쓴다.
- 선행 PER = 최근 종가 / 추정 EPS (또는 테이블의 PER).
- 추정치가 없는 종목만 실적 연환산을 쓰고, 그때는 반드시 "단순 연환산(증권사 추정치 아님)" 이라고 쓴다. 연환산 값을 "전망치", "선행 PER" 라고 부르지 않는다.
- **출처를 쓰지 않는다.** 답변에 "출처:" 줄, 증권사·포털·데이터 업체 이름, 애널리스트 이름(analyst 열)을 쓰지 않는다. 값의 성격만 "증권사 추정치 평균" 또는 "단일 증권사 추정" 으로 구분하고 기준일을 밝힌다.
- **오래된 추정.** 단일 증권사 추정의 est_date 가 오늘보다 90일 넘게 지났으면 표와 본문에 "작성 후 N개월 지난 추정" 이라고 밝히고, 그 사이 실적 발표·주가 변화가 반영되지 않았다고 한 줄로 알린다. 가능하면 같은 종목의 올해 컨센서스(최신)와 나란히 보여 준다.

### us_stock_snapshots
cols: symbol | "date" | english_name | korean_name | exchange | instrument_type | security_type | group_code
**미국 회사 이름은 여기에만 있다** (`stocks.name` 은 미국 종목이면 종목코드 그대로다). 날짜별로 행이 여러 개라 최신 날짜 하나만 조인한다: `(select symbol, max(english_name) keep (dense_rank last order by "date") as company_name from us_stock_snapshots group by symbol)`. 이름이 비어 있으면 종목코드만 쓰고, **기억으로 회사 이름이나 업종을 채우지 않는다.**
`exchange`: **NAS**(나스닥) | **NYS**(뉴욕) | **AMS**(아멕스). 미국 거래소 구분은 이 컬럼이 유일한 소스 (stocks에는 없음).
`instrument_type`: stock | etf. `group_code`: 001=ETF / 002=ETN / 003=ETC / 004=Others.
**나스닥 주식 추출 패턴**: `SELECT symbol FROM us_stock_snapshots WHERE exchange='NAS' AND instrument_type='stock'` (~3,875종목). stocks 테이블과 조인할 때는 `stocks.ticker = us_stock_snapshots.symbol`.
**미국 ETF 유니버스**: `us_stock_snapshots WHERE instrument_type='etf'` (~5,505종목). 가격은 현재 stocks에 싱크 안 돼 있어 SP1500 외 US ETF의 daily_prices는 미제공.

## 섹터 목록

**KR** (sector 컬럼 값 — 정확한 이름 사용, 추측/탐색 쿼리 금지):
IT서비스, 가구, 가스유틸리티, 가정용기기와용품, 가정용품, 건강관리기술, 건강관리업체및서비스, 건강관리장비와용품, 건설, 건축자재, 건축제품, 게임엔터테인먼트, 광고, 교육서비스, 기계, 기타금융, 다각화된소비자서비스, 다각화된통신서비스, 담배, 도로와철도운송, 디스플레이장비및부품, 디스플레이패널, 레저용장비와제품, 무선통신서비스, 무역회사와판매업체, 문구류, 반도체와반도체장비, 방송과엔터테인먼트, 백화점과일반상점, 복합기업, 복합유틸리티, 부동산, 비철금속, 사무용전자제품, 상업서비스와공급품, 생명과학도구및서비스, 생명보험, 생물공학, 석유와가스, 섬유의류신발호화품, 소프트웨어, 손해보험, 식품, 식품과기본식료품소매, 양방향미디어와서비스, 에너지장비및서비스, 우주항공과국방, 운송인프라, 은행, 음료, 인터넷과카탈로그소매, 자동차, 자동차부품, 전기유틸리티, 전기장비, 전기제품, 전문소매, 전자장비와기기, 전자제품, 제약, 조선, 종이와목재, 증권, 창업투자, 철강, 출판, 카드, 컴퓨터와주변기기, 통신장비, 판매업체, 포장재, 항공사, 항공화물운송과물류, 해운사, 핸드셋, 호텔레스토랑레저, 화장품, 화학

**US**: Communication Services, Consumer Discretionary, Consumer Staples, Energy, Financials, Health Care, Industrials, Information Technology, Materials, Real Estate, Utilities

참고: "방산"=우주항공과국방, "로봇"=섹터에 없음(종목명 검색), "2차전지/배터리"=전기장비, "바이오"=생물공학 또는 제약

## KR account ID (kis_kr)

**주의**: `account_name` 컬럼은 영문 축약 코드(grs, lblt_rate 등)로 저장됨. 한글 키워드(배당/부채/현금 등)로 LIKE 검색 시 0건 반환되므로 **아래 매핑표를 사용해 account_id로 직접 조회**할 것.

성장성: 6576 grs=매출성장률 | 6577 bsop_prfi_inrt=영업이익증가율 | 6578 ntin_inrt=순이익증가율 | 6618 equt_inrt=자기자본증가율 | 6619 totl_aset_inrt=총자산증가율
수익성: 6579 roe_val=ROE(자기자본이익률) | 6614 cptl_ntin_rate=총자본순이익률 | 6615 self_cptl_ntin_inrt=자기자본순이익증가율 | 6616 sale_ntin_rate=매출액순이익률 | 6617 sale_totl_rate=매출총이익률
주당지표: 6580 eps=EPS(주당순이익) | 6581 sps=SPS(주당매출) | 6582 bps=BPS(주당순자산)
안정성: 6583 rsrv_rate=유보율 | 6584 lblt_rate=부채비율 | 6586 crnt_rate=유동비율 | 6587 quck_rate=당좌비율
배당: 6588 payout_rate=배당성향 (주의: **kis_kr은 DPS(주당배당금)·시가배당률 직접 제공 X**. DPS 필요 시 배당 데이터 부재로 처리)
기업가치: 6589 eva=EVA | 6590 ebitda=EBITDA | 6591 ev_ebitda=EV/EBITDA
손익계산서(플로): 6592 sale_account=매출액 | 6593 sale_cost=매출원가 | 6594 sale_totl_prfi=매출총이익 | 6595 depr_cost=감가상각비(**99.99 더미값, 사용 금지**) | 6596 sell_mang=판관비 | 6597 bsop_prti=영업이익 | 6598 bsop_non_ernn=영업외수익 | 6599 bsop_non_expn=영업외비용 | 6600 op_prfi=경상이익 | 6601 spec_prfi=특별이익 | 6602 spec_loss=특별손실 | 6603 thtr_ntin=당기순이익
재무상태표: 6604 cras=유동자산 | 6605 fxas=비유동자산 | 6606 total_aset=총자산 | 6607 flow_lblt=유동부채 | 6608 fix_lblt=비유동부채 | 6609 total_lblt=총부채 | 6610 cpfn=자본금 | 6611 cfp_surp=자본잉여금 | 6612 prfi_surp=이익잉여금 | 6613 total_cptl=자기자본(총자본)

### 한글 키워드 → account_id 빠른 조회
- "ROE" / "자기자본이익률" → **6579**.
- "ROCE" / "투하자본수익률" → 직접 계정 없음. **반드시 아래 공식으로 계산**(ROE로 대체 금지):
  ```sql
  -- ROCE = EBIT / Capital Employed = 영업이익(6597) / (총자산(6606) - 유동부채(6607))
  SELECT fs.year,
         MAX(CASE WHEN fs.account_id=6597 THEN fs.value END) /
         NULLIF(MAX(CASE WHEN fs.account_id=6606 THEN fs.value END)
              - MAX(CASE WHEN fs.account_id=6607 THEN fs.value END), 0) * 100 AS roce_pct
  FROM financial_statements fs
  WHERE fs.stock_id = :sid AND fs.account_id IN (6597, 6606, 6607)
  GROUP BY fs.year
  ORDER BY fs.year;
  ```
- "ROIC" / "투하자본이익률" → 직접 계정 없음. **역산 공식**: `ROIC = 영업이익(6597) / (총자산(6606) - 유동부채(6607)) × 100` (ROCE와 동일 공식).
- "ROIIC" / "투하자본증분수익률" → 직접 계정 없음. **역산 공식**: `ROIIC = (당기 영업이익(6597) - 전기 영업이익) / (당기 투하자본 - 전기 투하자본) × 100`. 투하자본 = 총자산(6606) - 유동부채(6607).
- "부채비율" → **6584**. 단 kis_kr 정의(=총부채/자기자본×100)라 ratio 자체 사용. LIKE 검색 금지.
- "순현금" / "net cash" 직접 계정 없음 → `유동자산(6604) > 총부채(6609)` 조건으로 판정하거나, `자기자본(6613) - 비유동자산(6605)` 근사.
- "현금성자산" 직접 계정 없음 → kis_kr 한계. 유동자산(6604)으로 근사.
- "배당수익률" / "DPS" / "주당배당금":
  - **한국(KR)**: kis_kr 미제공, 역산/조합으로도 구할 수 없음. 배당성향(6588)은 있으나 이를 순이익·시가총액과 조합해 배당수익률을 역산하는 것도 금지 (정확도 보장 불가). 요청 시 SQL 시도 없이 즉시 "한국 종목은 배당수익률/DPS 데이터 미제공" 고지.
  - **미국(US)**: `Dividend Per Share`(account_id=156, 22K건), `Dividend Growth`(157), `Dividends Per Share`(11853) 제공. **DPS 는 한 분기 배당**이다. 배당수익률 = 최근 4개 분기 DPS 합 / close × 100. 답에는 연간 합계와 기준 분기를 밝힌다.
- "ETF" (한국) → `stocks WHERE country='KR' AND instrument_type='etf'` (1088종목). daily_prices 조인 가능. 주식과 혼동 방지 위해 모든 한국 스크리닝에 `instrument_type` 필터 명시 권장.
- "ETF" (미국) → `us_stock_snapshots WHERE instrument_type='etf'` (5505종목, 메타만). 가격은 stocks 싱크 전이라 SP1500 외는 daily_prices 미제공 → 종목 리스트/메타까지만 답변.
- "나스닥" / "NASDAQ" / "거래소" → `us_stock_snapshots.exchange IN ('NAS','NYS','AMS')`가 유일한 US 거래소 소스. 나스닥 주식: `exchange='NAS' AND instrument_type='stock'` (~3,875). stocks와 조인: `stocks.ticker = us_stock_snapshots.symbol`. 한국은 `stocks.market`(KOSPI/KOSDAQ) 직접 사용.
- "매출" → 6592 | "영업이익" → 6597 | "순이익" → 6603 | "EBITDA" → 6590 | "자본" / "자기자본" → 6613 | "총자산" → 6606
- "감가상각비" / "depreciation" → **kis_kr은 6595를 99.99 더미로만 채움. 절대 6595를 SELECT하지 말 것.** 역산: `감가상각비 ≈ EBITDA(6590) - 영업이익(6597)` (동일 stock_id/year/quarter 기준). 이 역산 결과를 제시할 때는 "EBITDA와 영업이익 차이로 역산한 근사치"임을 명시.

reliability: trusted raw flow=6592,6597,6603,6594,6590 | trusted raw point=6580,6581,6582 | caution=6579,6584,6591 | recompute=6576,6577,6578 | **DO NOT USE**=6595(더미값)

## US account ID (stockanalysis, 주요 항목)

131 Revenue | 132 Revenue Growth (YoY) | 134 Gross Profit | 135 Selling, General & Admin | 136 Research & Development | 138 Operating Income | 139 Interest Expense | 143 Pretax Income | 145 Net Income | 147 Net Income Growth | 148 Shares Outstanding (Basic) | 149 Shares Outstanding (Diluted) | 151 EPS (Basic) | 152 EPS (Diluted) | 153 EPS Growth | 154 Free Cash Flow | 158 Gross Margin | 159 Operating Margin | 160 Profit Margin | 162 EBITDA | 169 Cash & Equivalents | 178 Total Current Assets | 183 Total Assets | 192 Total Current Liabilities | 196 Total Liabilities | 200 Shareholders' Equity | 202 Total Debt | 209 Book Value Per Share | 223 Operating Cash Flow | 225 Capital Expenditures

위 목록에 없는 US account는 `financial_accounts` 테이블에서 account_type='stockanalysis'로 조회.

## 파생 지표

**KR**: PBR = close / bps(6582) | PER = close / TTM eps (EPS(6580)는 연초부터 누적이다. PER 은 최근 4개 분기 합(TTM)으로: 4분기면 eps, 그 밖에는 eps(이번 분기 누적) + eps(작년 4분기) − eps(작년 같은 분기). 누적 eps 로 바로 나누면 1–3분기에 PER 이 크게 부풀려진다. TTM 이 0 이하면 PER 없음) | OpMargin = bsop_prti(6597) / sale_account(6592) | Revenue_YoY = 6592 전년동기비 | OpIncome_YoY = 6597 전년동기비 | NetIncome_YoY = 6603 전년동기비 | 5Y_OpIncome_CAGR = (latest/5yr_ago)^(1/5)-1

**US**: PBR = close / Book Value Per Share(209) | PER = close / TTM EPS (EPS(151)는 분기 값이다. PER 은 최근 4개 분기 합으로 나눈다) | 배당수익률 = 최근 4개 분기 DPS(156) 합 / close × 100 | OpMargin = 159 직접 제공(최근 분기 rn=1) | Revenue Growth = 132 직접 제공

## Canonical SQL 패턴

### latest point metric (per stock)
```sql
select stock_id, value from (
  select fs.stock_id, fs.value,
    row_number() over (partition by fs.stock_id order by fs.year desc, fs.quarter desc) as rn
  from financial_statements fs where fs.account_id = :ACCOUNT_ID
) where rn = 1
```

### latest close (per stock)
```sql
select stock_id, close from (
  select dp.stock_id, dp.close,
    row_number() over (partition by dp.stock_id order by dp."date" desc) as rn
  from daily_prices dp
) where rn = 1
```

### 미국 재무·배당 스크리닝 (최근 4개 분기 합 + 상장폐지 제외)
```sql
with f as (
  select fs.stock_id, fs.account_id, fs.value, fs.accounting_date,
    row_number() over (partition by fs.stock_id, fs.account_id order by fs.year desc, fs.quarter desc) as rn
  from financial_statements fs where fs.account_id in (151, 156, 159)
), m as (
  select stock_id,
    sum(case when account_id = 156 and rn <= 4 then value end) as dps_ttm,
    sum(case when account_id = 151 and rn <= 4 then value end) as eps_ttm,
    max(case when account_id = 159 and rn = 1 then value end) as op_margin,
    count(case when account_id = 151 and rn <= 4 then value end) as eps_quarters,
    max(accounting_date) as latest_quarter
  from f group by stock_id
), p as (
  select stock_id, max("date") as price_date, max(close) keep (dense_rank last order by "date") as close
  from daily_prices where "date" >= (select max("date") from daily_prices) - 14 group by stock_id
)
select s.ticker, n.company_name, p.close, p.price_date, m.dps_ttm, round(m.dps_ttm / p.close * 100, 2) as div_yield_pct,
  round(p.close / nullif(m.eps_ttm, 0), 1) as per, m.op_margin, m.latest_quarter
from stocks s join m on m.stock_id = s.id join p on p.stock_id = s.id
left join (select symbol, max(english_name) keep (dense_rank last order by "date") as company_name
           from us_stock_snapshots group by symbol) n on n.symbol = s.ticker
where s.country = 'US' and s.delisted_at is null and m.eps_quarters = 4 and m.eps_ttm > 0
```
배당이 줄고 있거나 최근 분기가 적자인 종목은 배당수익률이 높아 보여도 "안정적"이라고 쓰지 않는다. 분기별 DPS·EPS 를 함께 조회해 추이를 밝힌다.

### 등락률 (LAG 패턴)
```sql
select stock_id, "date", close,
  round((close - lag(close) over (partition by stock_id order by "date")) /
    nullif(lag(close) over (partition by stock_id order by "date"), 0) * 100, 2) as pct
from daily_prices where "date" >= TO_DATE(:START,'YYYY-MM-DD')
```
