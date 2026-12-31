# Schema Reference (compact)

## 규칙
- stocks가 앵커. stock_id는 stocks.id에서. 없는 컬럼 상상 금지. proxy 대체 금지.
- Oracle: `;` 금지, `LIMIT` 금지 → `FETCH FIRST`, `"date"` 쌍따옴표, `TO_DATE()`.
- Oracle 집계: SELECT에 `MAX/MIN/SUM/COUNT`와 일반 컬럼을 섞으면 반드시 `GROUP BY`에 일반 컬럼 포함. 안 하면 `ORA-00937`. 집계 결과를 단일 값으로 쓰려면 서브쿼리/CTE로 분리할 것.
- 넓은 표현: 실적→매출/영업이익/순이익, 밸류→PER/PBR/EV_EBITDA, 수급→순매수.
- 같은 목표의 SQL은 **최대 3회** (에러·빈 결과 모두). 3회 후 결과 없으면 즉시 unavailable 안내, 우회 시도 금지. 성공한 SQL 반복 금지.

## 테이블
stocks: id|ticker|name|country|market|instrument_type|delisted_at(상장폐지일) (KR: stock|etf 1088개. US: stock만 싱크/SP1500 고정. ETF 필터 시 `instrument_type='etf'`, 주식만은 `='stock'`)
us_stock_snapshots: symbol|"date"|english_name|korean_name|exchange|instrument_type|security_type|group_code (**나스닥: exchange='NAS'**, NYS/AMS도 동일. US ETF 유니버스 5505 여기만 있음, 가격 미싱크). **미국 회사 이름은 여기 english_name·korean_name 에만 있다**(stocks.name 은 종목코드). symbol 별 최신 "date" 한 행만 조인, 이름이 없으면 종목코드만 쓰고 기억으로 채우지 않는다
daily_prices: stock_id|"date"|open|high|low|close|volume (NO per/pbr/market_cap — 등락률은 LAG)
benchmark_daily_prices: symbol|"date"|close (KS11/SPY/QQQ)
financial_statements: stock_id|account_id|year|quarter|value (long table, account_id는 목록에서만)
financial_accounts: id|account_name|account_type
kr_investor_trade_daily: stock_id|"date"|foreign/personal/institution/etc_corp_net_value|close (*_value=백만원, etc_corp=기타법인: 개인·외국인·기관과 비슷하거나 크면 표·본문에 포함)
kr_program_trade_daily: stock_id|"date"|program_net_value|close (*_value=원, 백만원 아님 — 억원은 /1e8)
kr_market_investor_daily: market_code|"date"|foreign/personal/institution_net_value (*_value=백만원)
kr_market_program_daily: market_code|"date"|whole/arbitrage/nonarbitrage_net_value (*_value=백만원)
**수급 날짜 규칙**: 수급 테이블(kr_investor/program/market_*)은 T+1 지연. SYSDATE/CURRENT_DATE/오늘·어제 날짜 하드코딩 금지. 반드시 `(SELECT MAX("date") FROM 해당테이블)` 서브쿼리로 최신 날짜 기준 조회.
**벤치마크 날짜 규칙**: daily_prices와 benchmark_daily_prices의 거래일이 다를 수 있다. 초과수익 등 벤치마크 비교 시 기준 날짜(시작/종료)를 반드시 benchmark_daily_prices에서 추출하거나, 정확한 날짜가 없으면 `<=`/`>=`로 가장 가까운 날짜를 사용할 것. 두 테이블을 exact date JOIN하면 NULL 발생.
stock_sectors: stock_id|sector|sector_group
kr_loan_daily: stock_id|"date"|remaining_qty|remaining_amount(백만원)
kr_short_sale_daily: stock_id|"date"|short_sale_qty/value|short_sale_volume_ratio (*_value=원, 백만원 아님 — 억원은 /1e8)
kr_stock_snapshots: ticker|"date"|market_cap(억원 — 시총 5,000억 이상은 >= 5000, 삼성전자 약 13,000,000)|listed_shares|kospi200_sector (join via ticker, from 2026-03-09)
kr_consensus_naver_current: code(=stocks.ticker)|ptype('annual'|'quarter')|period('YYYYMM')|is_consensus(1=증권사 추정치 평균, 0=확정 실적)|account|value|valid_from (**추정치·전망 질문은 여기부터**. account: 매출액·영업이익·당기순이익=억원 | EPS·BPS·주당배당금=원 | PER·PBR=배 | ROE·영업이익률·순이익률=%. 추정치는 연간 올해(예: 202612) 약 700종목, 분기 다음 분기 약 650종목. 행이 없으면 그 종목은 추정치 없음)
kr_consensus_naver: 위와 같은 열 + valid_to (이력. 특정일 기준: `valid_from <= 날짜 AND (valid_to IS NULL OR valid_to > 날짜)`. 추정치 상향·하향 추이는 여기서. 2026-10-29~)
kr_consensus_kis_current: code|block|row_no|period('2025.12' 확정, '2026.12E'·'2027.12E' 추정)|value|analyst|est_date|rcmd(투자의견) (단일 증권사 추정, 약 180종목, **내년(2027) 추정은 여기만 있음**. 확인된 행만 사용: block='output2' row_no 0 매출액(억원)·2 영업이익(억원)·4 순이익(억원) / row_no 1·3·5 는 각 증가율×10. block='output3' row_no 1 EPS×10(원)·3 PER×10·5 ROE×10·6 부채비율×10. 그 밖의 행은 의미 미확인 — 쓰지 말 것)
**추정치 규칙**: "내년 실적", "예상 매출", "선행 PER", "컨센서스", "전망치" 질문은 먼저 위 테이블을 조회한다. "내년"(다음 해)을 물으면 컨센서스(올해 연간)와 함께 kr_consensus_kis_current 의 다음 해 추정(예: '2027.12E')도 같은 턴에 조회해, 있는 종목은 내년 숫자를 같이 보여 주고 없는 종목은 "내년 추정 없음" 이라고 쓴다. 선행 PER = 최근 종가 / 추정 EPS (또는 테이블의 PER 값). 추정치가 없는 종목만 실적 연환산을 쓰되 반드시 "단순 연환산(증권사 추정치 아님)" 이라고 쓴다. **출처를 쓰지 않는다**: 답변에 "출처:" 줄, 증권사·포털·데이터 업체 이름, 애널리스트 이름을 쓰지 않는다. 값의 성격만 "증권사 추정치 평균" 또는 "단일 증권사 추정" 으로 구분하고 기준일(valid_from/est_date)을 밝힌다. **오래된 추정**: 단일 증권사 추정의 est_date 가 오늘보다 90일 넘게 지났으면 표와 본문에 "작성 후 N개월 지난 추정" 이라고 밝히고, 그 사이 실적 발표·주가 변화가 반영되지 않았다고 한 줄로 알린다. 가능하면 같은 종목의 올해 컨센서스(최신)와 나란히 보여 준다.

## KR 주요 account (account_name은 영문코드 grs/lblt_rate 등 — 한글 LIKE 검색 금지, id 직접 사용)
플로: 6592 매출 | 6597 영업이익 | 6603 순이익 | 6594 매출총이익 | 6590 ebitda | 6591 ev_ebitda | 6595 감가상각비(**99.99 더미, SELECT 금지. 역산: 6590-6597**)
주당/수익성: 6580 eps | 6581 sps | 6582 bps | 6579 ROE | 6614 총자본순이익률 | 6616 매출액순이익률 | 6617 매출총이익률
성장: 6576 매출성장률 | 6577 영업이익증가율 | 6578 순이익증가율 | 6618 자기자본증가율 | 6619 총자산증가율
안정/배당: 6583 유보율 | 6584 부채비율 | 6586 유동비율 | 6587 당좌비율 | 6588 배당성향
재무상태: 6604 유동자산 | 6605 비유동자산 | 6606 총자산 | 6607 유동부채 | 6608 비유동부채 | 6609 총부채 | 6613 자기자본
**KR 미제공 (역산/조합도 금지, SQL 시도 없이 즉시 "미제공" 고지)**: DPS/배당금/배당수익률/시가배당률. 현금성자산 직접.
**KR 역산 가능**: ROCE/ROIC=영업이익(6597)/(총자산(6606)-유동부채(6607))×100. ROIIC=(당기영업이익-전기영업이익)/(당기투하자본-전기투하자본)×100. 투하자본=총자산(6606)-유동부채(6607). 순현금=유동자산(6604)>총부채(6609) 판정.
**US 배당**: DPS(156), Dividend Growth(157), Dividends Per Share(11853) 제공. **DPS 는 한 분기 값 → 배당수익률=최근 4개 분기 DPS 합/close×100**. US EPS·매출·이익도 분기 값. (한국 ETF는 `stocks.instrument_type='etf'`, 나스닥은 `us_stock_snapshots.exchange='NAS'` 이제 제공.)

## US 주요 account (stockanalysis)
131 Revenue | 132 Revenue Growth | 134 Gross Profit | 138 Operating Income | 145 Net Income | 147 Net Income Growth | 151 EPS Basic | 152 EPS Diluted | 153 EPS Growth | 154 FCF | 156 DPS | 157 Dividend Growth | 158 Gross Margin | 159 Operating Margin | 160 Profit Margin | 162 EBITDA | 178 Total Current Assets | 183 Total Assets | 192 Total Current Liabilities | 196 Total Liabilities | 200 Shareholders' Equity | 202 Total Debt | 209 Book Value Per Share | 223 Operating Cash Flow | 225 CapEx

## 파생 지표
KR: PBR=close/bps(6582) | PER=close/TTM eps (EPS(6580)는 연초부터 누적이다. PER 은 최근 4개 분기 합(TTM)으로: 4분기면 eps, 그 밖에는 eps(이번 분기 누적) + eps(작년 4분기) − eps(작년 같은 분기). 누적 eps 로 바로 나누면 1–3분기에 PER 이 크게 부풀려진다. TTM 이 0 이하면 PER 없음) | OpMargin=6597/6592
US: PBR=close/bvps(209) | PER=close/TTM eps (EPS(151)는 분기 값이다. PER 은 최근 4개 분기 합으로 나눈다) | 배당수익률=최근 4개 분기 DPS(156) 합/close×100 | OpMargin=159 최근 분기
**financial_statements 를 기간 조건 없이 MAX/SUM(value) 금지**(과거 전체 최댓값이 나옴, 실행 전에 막힘): row_number() over(partition by stock_id, account_id order by year desc, quarter desc) rn → 비율은 rn=1, US 주당·손익은 rn<=4 합. 스크리닝은 `stocks.delisted_at IS NULL` 필수.
PER/PBR 계산: financial_statements(해당 account_id) JOIN daily_prices ON stock_id, latest quarter

## 데이터 커버리지 (백테스트 기간 설정 시 필수 확인)
백테스트의 재무 조건(PER·PBR·ROE·이익률·증가율·부채비율·시가총액)은 SQL 로 쓰지 말고 run_backtest 의 conditions·rank_by 로 넘긴다.
daily_prices: 2009-12-31~ | financial_statements: 2004-Q1~ | benchmark_daily_prices: 2009-12-31~
kr_short_sale_daily: 2024-01-02~ | kr_loan_daily: 2024-01-02~
kr_market_investor_daily: 2024-12-16~ | kr_program_trade_daily: 2025-07-03~
kr_investor_trade_daily: 2026-01-23~ (≈2.5개월) | kr_stock_snapshots: 2026-03-09~ (스크리닝 전용)
kr_consensus_*: 2026-10-29~ (추정치 이력은 이 날짜부터만. 백테스트 불가)
수급 조건 백테스트는 데이터 시작일 이후 기간만 유효. 부족 시 가용 기간으로 조정하거나 사용자에게 안내.

섹터 목록, 전체 account list, canonical SQL 패턴 → 이전 컨텍스트 참조.
