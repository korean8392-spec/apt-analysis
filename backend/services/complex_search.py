import asyncio
import re
from collections import Counter

from config import has_molit_key
from clients import geocode as geocode_client
from clients import molit_apt_basis, molit_apt_list, molit_building, molit_rent, molit_trade
from clients import commercial as commercial_client
from clients import schools as schools_client
from clients import subway as subway_client
from services import dong_codes, valuation


def make_complex_key(sigungu_code: str, apt_name: str) -> str:
    return f"{sigungu_code}:{molit_apt_list.normalize_name(apt_name)}"


def _extract_jibun_token(addr: str) -> str | None:
    """'...동 1014-3 대치삼성'처럼 지번 뒤에 단지명이 붙은 문자열에서 지번 토큰만 뽑는다."""
    for tok in addr.split():
        if re.fullmatch(r"\d+(-\d+)?", tok):
            return tok
    return None


def _combined_phases(name: str) -> list[int]:
    """'압구정 현대(10,13,14차)'처럼 한 건에 여러 차수가 묶여 등록된 이름에서 차수 목록을 뽑는다.
    묶음이 아니면(예: '압구정현대8차') 빈 리스트."""
    m = re.search(r"(\d+(?:\s*[,·/&]\s*\d+)+)\s*차", name)
    if m:
        return [int(n) for n in re.findall(r"\d+", m.group(1))]
    m = re.search(r"(\d+)\s*[~∼-]\s*(\d+)\s*차", name)
    if m:
        start, end = int(m.group(1)), int(m.group(2))
        if 0 < end - start <= 20:
            return list(range(start, end + 1))
    return []


async def _enrich_candidate(c: dict) -> dict:
    """후보 확인용으로 지번주소/세대수/준공연도를 붙인다. 단지목록 API는 식별정보만 주기
    때문에 기본정보 API(kaptCode 단건, 90일 캐시)를 쓰며, 실패해도 후보 자체는 그대로 보여준다."""
    out = dict(c)  # 단지목록 캐시 원본을 건드리지 않도록 복사
    out["combined_phases"] = _combined_phases(c["name"])
    out["jibun_address"] = None
    out["household_cnt"] = None
    out["use_approval_year"] = None
    if not c.get("kapt_code"):
        return out
    try:
        basis = await molit_apt_basis.get_apt_basis(c["kapt_code"])
    except Exception:
        return out
    if basis:
        out["jibun_address"] = basis.get("address")
        out["household_cnt"] = basis.get("household_cnt")
        use_date = basis.get("use_approval_date") or ""
        out["use_approval_year"] = use_date[:4] if len(use_date) >= 4 else None
    return out


_resolve_sigungu = dong_codes.resolve_sigungu

# 단지 검색 한 번이 Render의 요청 제한(약 100초) 안에 끝나도록 매매/전월세 조회에 시간 예산을 둔다.
TRADE_BUDGET_SEC = 45
RENT_BUDGET_SEC = 25


async def find_complex_candidates(sigungu_keyword: str, apt_name: str) -> dict:
    """사용자가 입력한 단지명과 이름이 비슷한 후보들을 반환한다(확인용, 실거래가 조회 전)."""
    if not has_molit_key():
        raise RuntimeError(
            "공공데이터포털 서비스키(MOLIT_SERVICE_KEY)가 설정되지 않았습니다. "
            ".env 파일에 키를 넣고 서버를 재시작하세요."
        )
    sigungu = _resolve_sigungu(sigungu_keyword)
    apt_list = await molit_apt_list.get_apt_list(sigungu["code"])
    candidates = molit_apt_list.find_candidates(apt_list, apt_name, limit=5)
    candidates = list(await asyncio.gather(*(_enrich_candidate(c) for c in candidates)))
    return {
        "sigungu": {"sido": sigungu["sido"], "sigungu": sigungu["sigungu"], "code": sigungu["code"]},
        "candidates": candidates,
    }


async def search_complex(
    sigungu_keyword: str,
    apt_name: str,
    kapt_code: str | None = None,
    jibun: str | None = None,
) -> dict:
    if not has_molit_key():
        raise RuntimeError(
            "공공데이터포털 서비스키(MOLIT_SERVICE_KEY)가 설정되지 않았습니다. "
            ".env 파일에 키를 넣고 서버를 재시작하세요."
        )

    sigungu = _resolve_sigungu(sigungu_keyword)
    sigungu_cd = sigungu["code"]

    apt_list = await molit_apt_list.get_apt_list(sigungu_cd)
    matched = (
        molit_apt_list.find_by_kapt_code(apt_list, kapt_code)
        if kapt_code
        else molit_apt_list.find_best_match(apt_list, apt_name)
    )

    # 단지목록에서 정확히 매칭되는 단지가 없으면(matched=None), "주공2"처럼 지역명 없이
    # 사업주체명+번호만 쓰는 실거래가 표기가 통합 등록 단지("구로주공")에 해당하는지
    # 최후로 한 번 더 시도한다 — 실거래가/제목 매칭(target_norm)에는 영향을 주지 않고
    # 기본정보/건축물대장 조회에만 쓴다(잘못 쓰면 세대수 등이 실제 단지가 아니라 통합
    # 단지 전체 수치로 나와 오해를 줄 수 있으므로, 프런트에 "통합 등록 단지 참고용"임을
    # 반드시 표시해야 한다).
    registry_parent = None
    if not matched:
        registry_parent = molit_apt_list.find_registry_parent(apt_list, apt_name)
    info_source = matched or registry_parent
    is_combined_registry = registry_parent is not None and matched is None

    basis_info = None
    basis_info_error = None
    if info_source and info_source.get("kapt_code"):
        try:
            basis_info = await molit_apt_basis.get_apt_basis(info_source["kapt_code"])
        except molit_apt_basis.ApiNotRegisteredError as e:
            basis_info_error = str(e)

    # 지번(건축물대장) 모드: 하나의 지번 = 하나의 건축물대장(총괄표제부) = 별도 단지로 취급한다.
    # 단지명 표기는 등록기관마다 달라(예: "현대10", "압구정현대10차") 이름 매칭으로는 차수를
    # 정확히 나눌 수 없지만, 실거래가에는 지번이 있어 대장 단위로는 정확히 묶을 수 있다.
    parcel_mode = bool(jibun and matched and matched.get("dong"))
    parcel_recap = None
    if parcel_mode:
        try:
            parcel_recap = await _parcel_recap(sigungu_cd, matched, jibun)
        except molit_building.ApiNotRegisteredError:
            parcel_recap = None
        # K-apt 기본정보는 묶음 전체 기준이라, 이 지번 대장의 값으로 바꿔 보여준다.
        basis_info = _parcel_basis_info(matched, jibun, parcel_recap)
        basis_info_error = None

    # 국토부 연결이 느리면 36개월 조회가 Render의 요청 제한(약 100초)을 넘겨 HTML 오류 화면이 나가므로,
    # 시간 예산 안에 받은 달만으로 진행하고 못 받은 달은 결과에 표시한다(받은 달은 캐시에 남아 재조회 시 완성).
    trades_raw, missing_trade_months, trade_error = await molit_trade.get_trades_partial(
        sigungu_cd, months=36, budget_sec=TRADE_BUDGET_SEC
    )
    if not trades_raw and missing_trade_months:
        raise trade_error or TimeoutError("국토부 실거래가 응답이 너무 늦어 조회하지 못했습니다.")

    # 실거래가의 아파트명 표기는 등록기관마다 달라(예: 검색어 "삼환로즈빌" vs 공식명
    # "고척삼환로즈빌") 부분 포함 매칭이 필요하지만, AptListService4에서 이미 정식
    # 단지명을 알아냈다면 그걸 기준으로 매칭하는 게 사용자가 입력한 축약어보다 훨씬
    # 정확하다(짧고 일반적인 검색어일수록 다른 단지와 오매칭될 위험이 큼).
    target_norm = molit_apt_list.normalize_name(matched["name"] if matched else apt_name)
    matched_trades = [
        t for t in trades_raw
        if molit_apt_list.fuzzy_name_matches(target_norm, molit_apt_list.normalize_name(t["apt_name"]))
    ]
    if not matched_trades and matched:
        # 확정된 단지인데도 못 찾으면, "N단지" 표기 유무 차이(예: 공식명 "목련3단지우성"
        # vs 실거래가 표기 "목련우성")를 보완하는 완화된 매칭으로 재시도한다.
        matched_trades = [
            t for t in trades_raw
            if molit_apt_list.fuzzy_name_matches_relaxed(
                target_norm, molit_apt_list.normalize_name(t["apt_name"])
            )
        ]

    if parcel_mode:
        matched_trades = [
            t for t in trades_raw
            if t.get("dong") == matched["dong"] and t.get("jibun") == jibun
        ]
        if not matched_trades:
            raise ValueError(
                f"{matched['dong']} {jibun}번지에서 최근 36개월 실거래가를 찾지 못했습니다."
            )

    if not matched_trades and not matched:
        raise ValueError(
            f"'{sigungu['sido']} {sigungu['sigungu']}'에서 '{apt_name}' 단지를 "
            f"실거래가/단지목록 어디에서도 찾지 못했습니다. 단지명을 정확히 입력했는지 확인하세요."
        )

    # 실거래가의 "주공N"류 짧은 단지명은 같은 시군구 내 다른 법정동의 무관한 단지와
    # 완전히 동일한 표기를 공유하는 경우가 있다(실제 발견: 광명시 "주공12"가 철산동
    # 철산주공12단지와 하안동의 별개 단지 둘 다에 쓰임). 단지목록에서 확정된 법정동을
    # 알고 있다면, 그 동과 다른 실거래가 건은 다른 단지의 데이터이므로 제외한다.
    if matched and matched.get("dong") and matched_trades:
        same_dong_trades = [t for t in matched_trades if t.get("dong") == matched["dong"]]
        if same_dong_trades:
            matched_trades = same_dong_trades

    valuations = valuation.build_valuation(matched_trades)

    rents_raw, missing_rent_months, _ = await molit_rent.get_rents_partial(
        sigungu_cd, months=12, budget_sec=RENT_BUDGET_SEC
    )
    matched_rents = [
        r for r in rents_raw
        if molit_apt_list.fuzzy_name_matches(target_norm, molit_apt_list.normalize_name(r["apt_name"]))
    ]
    if not matched_rents and matched:
        matched_rents = [
            r for r in rents_raw
            if molit_apt_list.fuzzy_name_matches_relaxed(
                target_norm, molit_apt_list.normalize_name(r["apt_name"])
            )
        ]
    if matched and matched.get("dong") and matched_rents:
        same_dong_rents = [r for r in matched_rents if r.get("dong") == matched["dong"]]
        if same_dong_rents:
            matched_rents = same_dong_rents
    if parcel_mode:
        matched_rents = [
            r for r in rents_raw
            if r.get("dong") == matched["dong"] and r.get("jibun") == jibun
        ]
    jeonse_summary = valuation.build_jeonse_summary(matched_rents)

    for v in valuations:
        best = None
        best_diff = None
        for j in jeonse_summary:
            diff = abs(j["avg_exclusive_area"] - v["avg_exclusive_area"])
            if diff <= 3 and (best_diff is None or diff < best_diff):
                best, best_diff = j, diff
        if best and v.get("fair_price_10k"):
            v["jeonse_median_10k"] = best["jeonse_median_10k"]
            v["jeonse_max_10k"] = best["jeonse_max_10k"]
            v["jeonse_latest_10k"] = best["jeonse_latest_10k"]
            v["jeonse_latest_date"] = best["jeonse_latest_date"]
            v["jeonse_sample_count_1y"] = best["jeonse_sample_count_1y"]
            v["jeonse_trades_1y"] = best["jeonse_trades_1y"]
            v["jeonse_ratio_pct"] = round(
                best["jeonse_median_10k"] / v["fair_price_10k"] * 100, 1
            )
        else:
            v["jeonse_median_10k"] = None
            v["jeonse_max_10k"] = None
            v["jeonse_trades_1y"] = []
            v["jeonse_latest_10k"] = None
            v["jeonse_latest_date"] = None
            v["jeonse_sample_count_1y"] = 0
            v["jeonse_ratio_pct"] = None

    # 지번(동+번지) 결정: 기본정보(basis_info) 주소가 가장 정확하고, 없으면 실거래가 내역 중
    # 가장 흔한 지번을 사용한다. 지오코딩과 건축물대장 조회 둘 다 이 지번을 공유한다.
    dong = None
    jibun_token = None
    if basis_info and basis_info.get("address"):
        jibun_token = _extract_jibun_token(basis_info["address"])
        dong = None  # kaptAddr 자체를 지오코딩 질의로 사용
    if not jibun_token:
        dong_jibun_pairs = [
            (t["dong"], t["jibun"]) for t in matched_trades if t.get("dong") and t.get("jibun")
        ]
        if dong_jibun_pairs:
            dong, jibun_token = Counter(dong_jibun_pairs).most_common(1)[0][0]

    # 지오코딩은 지번주소보다 도로명주소가 OSM/Nominatim에서 훨씬 정확하게 잡힌다
    # (실제 테스트 결과 지번주소는 동 중심으로 뭉뚱그려지는 반면, 도로명주소는 단지 내부
    # POI까지 정확히 매칭됨) — 그래서 도로명주소를 최우선으로 사용한다.
    geocode_result = None
    geocode_query = None
    if basis_info and basis_info.get("road_address"):
        geocode_query = basis_info["road_address"]
    elif basis_info and basis_info.get("address"):
        geocode_query = _address_up_to_jibun(basis_info["address"])
    elif dong and jibun_token:
        geocode_query = f"{sigungu['sido']} {sigungu['sigungu']} {dong} {jibun_token}"
    elif matched and matched.get("address"):
        geocode_query = matched["address"]

    if geocode_query:
        try:
            geocode_result = await geocode_client.geocode(geocode_query)
        except Exception:
            geocode_result = None

    # 인근 지하철역(역명/노선) — 좌표가 있어야 조회 가능하며, 부가 정보이므로 실패해도
    # 검색 전체에 영향을 주지 않는다(subway_client 내부에서 이미 예외를 흡수함).
    subway_info = None
    school_info = None
    if geocode_result:
        subway_info = await subway_client.find_nearest_station(
            geocode_result["lat"], geocode_result["lon"]
        )
        # 인근 초·중학교 — "가장 가까운" 학교일 뿐 실제 배정 학교가 아니다(통학구역
        # 경계 데이터는 공개 API로 제공되지 않음). 프런트에서 반드시 그 점을 명시한다.
        school_info = await schools_client.find_nearby_schools(
            geocode_result["lat"], geocode_result["lon"]
        )
        # 인근 상권 밀집도(반경 500m 음식점/카페/편의점 수) — 이름 붙은 상권 경계
        # 데이터는 공개 API로 없어서 개수를 밀집도 근사치로 쓴다.
        commercial_info = await commercial_client.get_commercial_density(
            geocode_result["lat"], geocode_result["lon"]
        )
    else:
        commercial_info = None

    # 건폐율/용적률 (건축물대장 표제부) — bjdCode(10자리, 시군구5+법정동5) + 지번 필요.
    building_info = None
    building_info_error = None
    bjd_code_10 = None
    if basis_info and basis_info.get("_raw", {}).get("bjdCode"):
        bjd_code_10 = basis_info["_raw"]["bjdCode"]
    elif matched and matched.get("bjd_code"):
        bjd_code_10 = matched["bjd_code"]

    # 대형/구축 단지는 여러 필지(지번)로 등록되어 있고 필지마다 총괄표제부 등록 상태가
    # 달라(예: 상계주공3단지 730-2는 98세대만 담긴 부실 레코드, 737번지가 2115세대짜리
    # 대표 레코드), 지번 후보를 여러 개 모아 그중 가장 대표성 있는 것을 고른다.
    jibun_candidates = []
    if jibun_token:
        jibun_candidates.append(jibun_token)
    trade_jibun_counts = Counter(t["jibun"] for t in matched_trades if t.get("jibun"))
    for jb, _ in trade_jibun_counts.most_common(4):
        if jb not in jibun_candidates:
            jibun_candidates.append(jb)

    if bjd_code_10 and len(bjd_code_10) == 10 and jibun_candidates:
        try:
            building_info = await molit_building.get_building_recap_info_best(
                bjd_code_10[:5], bjd_code_10[5:10], jibun_candidates
            )
        except molit_building.ApiNotRegisteredError as e:
            building_info_error = str(e)
        except RuntimeError as e:
            # 건축HUB API는 "서비스 연결실패 에러"처럼 일시적인 게이트웨이 오류를 종종
            # 반환한다(실제로 확인됨) — 건폐율/용적률은 부가 정보이므로, 이 실패로 검색
            # 전체를 실패시키지 않고 안내 메시지만 남긴다.
            building_info_error = f"건축물대장 조회 중 일시적인 오류가 발생했습니다: {e}"

    complex_key = make_complex_key(sigungu_cd, apt_name)
    matched_apt_name = matched["name"] if matched else apt_name
    parcel = None
    if parcel_mode:
        complex_key = make_complex_key(sigungu_cd, f"{matched['name']}#{jibun}")
        parcel = _parcel_summary(matched, jibun, parcel_recap)
        matched_apt_name = parcel["label"]

    return {
        "complex_key": complex_key,
        "sigungu": {"sido": sigungu["sido"], "sigungu": sigungu["sigungu"], "code": sigungu_cd},
        "matched_apt_name": matched_apt_name,
        "parcel": parcel,
        "official_info": matched,
        "basis_info": basis_info,
        "basis_info_error": basis_info_error,
        "basis_info_combined_registry_name": registry_parent["name"] if is_combined_registry else None,
        "building_info": building_info,
        "building_info_error": building_info_error,
        "subway_info": subway_info,
        "school_info": school_info,
        "commercial_info": commercial_info,
        "valuations": valuations,
        "trade_sample_total": len(matched_trades),
        "missing_months": missing_trade_months,
        "missing_rent_months": missing_rent_months,
        "geocode": geocode_result,
        "geocode_query": geocode_query,
    }


def _split_jibun(jibun: str) -> tuple[str, str]:
    bun, _, ji = jibun.partition("-")
    return bun.zfill(4), (ji or "0").zfill(4)


async def _parcel_recap(sigungu_cd: str, matched: dict, jibun: str) -> dict | None:
    bjd = matched.get("bjd_code") or ""
    if len(bjd) != 10:
        return None
    bun, ji = _split_jibun(jibun)
    try:
        return await molit_building.get_building_recap_info(bjd[:5], bjd[5:10], bun, ji)
    except molit_building.ApiNotRegisteredError:
        raise
    except RuntimeError:
        return None


def _last_trade_date(trades: list[dict]) -> str | None:
    dates = [
        f"{t['deal_year']}-{int(t['deal_month']):02d}-{int(t['deal_day']):02d}"
        for t in trades
        if t.get("deal_year") and t.get("deal_month") and t.get("deal_day")
    ]
    return max(dates) if dates else None


def _fmt_use_date(raw) -> str | None:
    raw = str(raw or "").strip()
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 and raw.isdigit() else None


def _parcel_basis_info(matched: dict, jibun: str, recap: dict | None) -> dict:
    """지번(건축물대장) 단위로 나눠 볼 때 화면에 보일 기본정보. 대장(총괄표제부) 값만 쓴다."""
    raw = (recap or {}).get("_raw") or {}
    hh = (recap or {}).get("household_cnt")
    return {
        "kapt_code": matched.get("kapt_code"),
        "name": raw.get("bldNm") or matched.get("name"),
        "address": f"{matched.get('address', '')} {jibun}".strip(),
        "road_address": None,
        "dong_cnt": (recap or {}).get("main_bld_cnt"),
        "household_cnt": int(hh) if str(hh or "").isdigit() else hh,
        "use_approval_date": _fmt_use_date(raw.get("useAprDay")),
        "total_floor_area": (recap or {}).get("total_area"),
        "top_floor": None,
        "heat_type": None,
        "_raw": {"bjdCode": matched.get("bjd_code")},
    }


def _parcel_summary(matched: dict, jibun: str, recap: dict | None) -> dict:
    base = re.sub(r"\(.*?\)", "", matched["name"]).strip()
    bld_name = ((recap or {}).get("_raw") or {}).get("bldNm") or None
    label = f"{base} · {jibun}번지" + (f" ({bld_name})" if bld_name and bld_name not in base else "")
    return {"jibun": jibun, "building_name": bld_name, "label": label}


def _family_trades(trades_raw: list[dict], matched: dict, target_norm: str) -> list[dict]:
    """같은 법정동에서 이 단지(군)에 속하는 실거래가: 이름이 매칭되거나, "현대10차"처럼
    법정동명을 뺀 핵심 이름("현대")으로 시작하는 거래. "신현대"처럼 앞에 글자가 붙은
    다른 단지는 제외한다."""
    dong = matched.get("dong") or ""
    stem = dong.removesuffix("동")
    core = target_norm[len(stem):] if stem and target_norm.startswith(stem) else target_norm
    pattern = re.compile(rf"^({re.escape(stem)})?{re.escape(core)}") if core else None
    out = []
    for t in trades_raw:
        if dong and t.get("dong") != dong:
            continue
        name = t.get("apt_name") or ""
        if molit_apt_list.fuzzy_name_matches(target_norm, molit_apt_list.normalize_name(name)):
            out.append(t)
            continue
        letters = re.sub(r"[^가-힣A-Za-z]", "", name).lower()
        letters = re.sub(r"(아파트|apt)?차?$", "", letters)
        if pattern and pattern.match(letters):
            out.append(t)
    return out


async def list_registry_parcels(sigungu_keyword: str, kapt_code: str) -> dict:
    """후보 단지를 건축물대장(지번) 단위로 나눠 목록을 만든다. 최근 36개월 안에 실거래가가
    있는 지번만 나온다(거래가 없는 지번은 가격 분석 대상이 아니므로)."""
    if not has_molit_key():
        raise RuntimeError(
            "공공데이터포털 서비스키(MOLIT_SERVICE_KEY)가 설정되지 않았습니다. "
            ".env 파일에 키를 넣고 서버를 재시작하세요."
        )
    sigungu = _resolve_sigungu(sigungu_keyword)
    apt_list = await molit_apt_list.get_apt_list(sigungu["code"])
    matched = molit_apt_list.find_by_kapt_code(apt_list, kapt_code)
    if not matched:
        raise ValueError("단지목록에서 해당 단지를 찾지 못했습니다.")

    trades_raw = await molit_trade.get_trades(sigungu["code"], months=36)
    target_norm = molit_apt_list.normalize_name(matched["name"])
    family = _family_trades(trades_raw, matched, target_norm)

    by_jibun: dict[str, list[dict]] = {}
    for t in family:
        if t.get("jibun"):
            by_jibun[t["jibun"]] = by_jibun.get(t["jibun"], []) + [t]

    sem = asyncio.Semaphore(5)

    async def one(jibun: str, trades: list[dict]) -> dict:
        async with sem:
            try:
                recap = await _parcel_recap(sigungu["code"], matched, jibun)
            except molit_building.ApiNotRegisteredError:
                recap = None
        raw = (recap or {}).get("_raw") or {}
        hh = (recap or {}).get("household_cnt")
        trades = [t for t in trades if not t.get("cancel_deal")]
        names = Counter(t["apt_name"] for t in trades).most_common(3)
        return {
            "jibun": jibun,
            "building_name": raw.get("bldNm") or None,
            "household_cnt": int(hh) if str(hh or "").isdigit() else hh,
            "use_approval_date": _fmt_use_date(raw.get("useAprDay")),
            "trade_count": len(trades),
            "last_trade_date": _last_trade_date(trades),
            "trade_names": [n for n, _ in names],
        }

    parcels = await asyncio.gather(*(one(j, ts) for j, ts in by_jibun.items()))

    def jibun_key(p: dict):
        bun, _, ji = p["jibun"].partition("-")
        return (int(bun) if bun.isdigit() else 10**9, int(ji) if ji.isdigit() else 0)

    return {
        "sigungu": {"sido": sigungu["sido"], "sigungu": sigungu["sigungu"], "code": sigungu["code"]},
        "complex_name": matched["name"],
        "dong": matched.get("dong"),
        "parcels": sorted(parcels, key=jibun_key),
    }


def _address_up_to_jibun(addr: str) -> str:
    tok = _extract_jibun_token(addr)
    if not tok:
        return addr
    idx = addr.split().index(tok)
    return " ".join(addr.split()[: idx + 1])
