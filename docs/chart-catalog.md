# 토스 차트 엔진 종목 목록 만들기

세션별 폴더에 지수 구성, 직전 NYSE 종가 기준 시가총액 순위, ETF 기초자산, 토스 종목 목록과 계좌별 거래 조건을 모읍니다. 도구가 티커를 기준으로 합쳐 차트 엔진이 읽는 JSON을 만듭니다. 과거 세션에는 당시 확보한 원본이 필요합니다. 오늘 조회한 종목 목록을 과거 날짜로 소급할 수 없습니다.

## 토스에서 종목 목록 받기

토스 조회 자격을 로컬 환경에 설정한 뒤 저장 폴더를 먼저 만들고 실행합니다. 미국 시장 코드 NYSE, NASDAQ, AMEX, US_ETC의 ACTIVE 목록을 각각 한 번씩 조회하고 마지막 수신 시각을 기록합니다. 토스는 하루 한 번 갱신하고 마켓별 전 종목을 한 응답에 반환합니다. 도구는 최초 조회로부터 24시간까지만 이 목록을 사용합니다. [토스증권 종목 조회 API](https://openapi.tossinvest.com/openapi-docs/latest/api-reference/Apis/StockInfoApi.md#listStocks)

```powershell
python -m chart_engine.catalog capture-toss --output .\session\toss.json
```

토스의 종목 상세 조회는 요청당 최대 200개 심볼의 종목 유형과 레버리지 배수 등을 제공합니다. 종목 상세의 필드에는 해당 계좌의 추가 예탁금 요건이 없습니다. 계좌에 적용되는 조건은 아래 `account.csv`에서 별도로 확인합니다. [토스증권 종목 상세](https://openapi.tossinvest.com/openapi-docs/latest/api-reference/Models/StockInfo.md)

## 입력 파일

지수 구성 자료는 Nasdaq과 S&P Dow Jones Indices, 거래소 주상장 원장은 NYSE 등 공급사의 해당 날짜 증권 자료를 사용합니다. 과거 구성 자료는 별도 이용 권한이 필요할 수 있습니다. NYSE 원장의 주상장 시장 정보와 직전 종가 기준 시가총액 자료는 각각 확인합니다. [Nasdaq-100 지수 구성](https://indexes.nasdaqomx.com/Index/Weighting/ndx) · [S&P 500 지수](https://www.spglobal.com/spdji/en/indices/equity/sp-500/) · [NYSE Group Security Master](https://www.nyse.com/data-products/catalog/nyse-group-security-master)

CSV는 UTF-8이며 첫 행에 아래 영문 열 이름을 사용합니다. 공급사 심볼과 토스 심볼 간 표기 차이, 주식 종류, 합병·상장 시장 변경을 해당 시점 기준으로 대조하여 동일한 대문자 티커로 내보냅니다. 같은 회사의 복수 주식 클래스와 ETF를 종목별로 한 행씩 작성합니다. 공급사가 내보낸 전체 목록에서 필요한 열을 복사하거나 열 이름을 매핑할 수 있습니다.

| 파일 | 필수 열 | 내용 |
| --- | --- | --- |
| `listings.csv` | `symbol,kind,listing_country,mic` | 기준 시점의 주상장 시장. 미국 종목은 `US`, 유형은 `stock` 또는 `etf`. 선택 열 `sector,industry`는 ETF 연결 분류와 동일한 체계를 사용합니다. |
| `nasdaq100.csv`, `sp500.csv` | `symbol` | 각 지수의 해당 세션 전체 구성 종목. 중복 편입은 자동 병합합니다. |
| `nyse.csv` | `symbol,nyse_rank` 또는 `symbol,prior_cap_usd` | 검증된 직전 거래일 XNYS 주상장 주식 순위 1~200. 시총 전체 자료를 쓸 때는 상장 원장 내 모든 XNYS 주식의 해당 종가 기준 USD 시가총액을 제공합니다. |
| `relations.csv` | `symbol,kind,target,evidence` | 미국 상장 ETF당 기초자산 연결 한 행. `kind`는 `index, stock, sector, industry` 중 하나, `target`은 `NASDAQ100, SP500, NYSE200` 중 하나 또는 실제 편입 종목의 티커·업종 이름. `evidence`는 발행사 자료의 당시 버전 참조입니다. |
| `account.csv` | `symbol,tradable,deposit_required,known_at,valid_from,valid_until,evidence` | 해당 계좌에서 거래할 수 있고 상품의 추가 예탁금 요건이 없다는 확인 근거. 확인된 정책이 여러 종목에 동일하게 적용되면 자료의 적용 범위 안에서 일괄 변환합니다. 거래 가능·추가 예탁금 여부는 각각 `true`, `false`, `unknown` 중 하나. 계좌 번호·키는 파일에 기재할 필요가 없습니다. |

신규 상장 종목은 `listings.csv`의 선택 열 `first_session,listing_evidence`에 실제 최초 거래 세션(미국 거래소 현지 날짜 `YYYY-MM-DD`)과 당시 확인한 거래소·발행사 원본 참조를 함께 넣습니다. 두 칸을 모두 비워도 됩니다. 데이터 수집 개시일, 지수 편입일, ETF 리브랜딩일은 최초 거래일을 입증하지 않습니다. 최초 세션이 200거래일 창의 첫날보다 늦다고 확인된 종목은 종목 목록에 남아 지표 준비 기간으로 표시됩니다. 상장일 근거가 없는 종목의 시세 누락은 일반 자료 누락으로 처리합니다.

계좌 증거가 미확인 또는 만료이거나 토스 목록에 없는 종목은 대상에서 제외됩니다. SOXL·SOXS는 발행사가 명시한 반도체 업종 일일 +3배·−3배 목표와 기준 시점의 산업 분류를 연결할 수 있습니다. 실제 포함 여부는 동일한 토스·계좌 조건을 거칩니다. [Direxion 펀드 자료](https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs)

## 세션 정보와 생성

같은 폴더의 `scope.json` 예시입니다. 숫자와 시각은 파일 형식 설명용입니다. 실제 세션에는 출처에서 확인한 증권 수를 넣습니다. 특히 지수의 회사 수와 구성 증권 수는 여러 종류의 주식 때문에 다를 수 있습니다. `evidence`는 각 원장·출처 버전, 자료 사용 가능 시각, ETF 조사 범위와 거래일을 확인할 수 있는 로컬 등록부를 가리킵니다. `complete`와 예상 건수는 해당 등록부 원본에서 확인합니다. 파일 해시는 출처를 대조하기 위한 값이며 자료의 진위는 출처 확인에 달려 있습니다.

```json
{
  "schema_version": 1,
  "known_at": "2026-11-25T14:00:00Z",
  "valid_from": "2026-11-25T14:00:00Z",
  "valid_until": "2026-11-25T22:00:00Z",
  "previous_session_close": "2026-11-24T21:00:00Z",
  "complete": true,
  "evidence": "session-source-register",
  "nyse_mode": "certified_top200",
  "expected_counts": {"nasdaq100": 101, "sp500": 503, "nyse": 200, "relations": 12}
}
```

`known_at`에는 구성·상장·ETF 관계·순위 자료가 모두 사용 가능해진 시각을 기록합니다. 모든 시각에는 UTC 오프셋을 넣습니다. 유효기간의 마지막 시각은 포함되지 않습니다. 종가 리플레이는 실제 종가·공시 수신 시각까지 효력이 확인된 자료가 필요합니다. 시총 전체 방식은 `nyse_mode`를 `all_primary_caps`로 설정합니다. 계좌 증거의 유효기간은 종목별로 관리합니다.

```powershell
python -m chart_engine.catalog build --inputs .\session --as-of "2026-11-25T16:00:00Z" --output .\session\universe.json
```

예시 날짜를 검증할 세션으로 바꿉니다. 도구는 원본 건수, 누락·중복 티커, 분류 불일치, 순위와 시각을 검사하고 원본 파일별 SHA-256과 함께 결과를 저장합니다. 계좌 확인이 하나도 없으면 적격 종목은 0개입니다. 원본과 JSON을 같은 세션 폴더에 보관하고, 갱신할 때는 새 파일명을 사용합니다.
