"""goal.com(日本版)から試合日程を取得する。

API-Football無料プランは/fixtures?date=が「当日±1日」程度しかアクセス
できず、試合予定サイトとしては致命的に狭かった。goal.com/jp/試合日程/
{日付} は日付ごとの静的ページ(JavaScript無効でも取得可能)で、任意の
未来日付・過去日付にアクセスでき、しかもチーム名・リーグ名が最初から
日本語で提供される。robots.txtも全面許可(Allow: /)。

このスクリプトはAPI-Footballを一切使わない(クオータ消費なし)。

出力データの日本人選手所属クラブのタグ付けは、team_idではなく
チーム名(日本語)の正規化一致で行う。goal.com側のチームIDが
API-Footballと異なる体系のため、data/jp_clubs.jsonのteam_name_ja
(サッカーキングでの表記)と照合する。表記ゆれで一致しないクラブが
出た場合はNAME_OVERRIDESで個別に吸収する。

使い方:
    python scrape_goal_fixtures.py
"""

import json
import re
import sys
import time
import unicodedata
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CLUBS_PATH = DATA_DIR / "jp_clubs.json"
OUTPUT_PATH = DATA_DIR / "fixtures.json"
HISTORY_PATH = DATA_DIR / "fixtures_history.json"
HISTORY_RETENTION_DAYS = 365

BASE_URL = "https://www.goal.com/jp/%E8%A9%A6%E5%90%88%E6%97%A5%E7%A8%8B/{date}"
DAYS_AHEAD = 7
DAYS_BEHIND = 7
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ja-JP,ja;q=0.9",
}
_MIN_INTERVAL_SEC = 2.0

# 対象リーグ。goal.comの(area, league_name)表記そのままをキーにする
# (どちらも日本語)。国内カップ戦は要検証(未観測のため表記が不確実)—
# 誤っていてもJP選手所属クラブの試合自体は名前一致で拾えるため、
# 全試合を並べる「対象リーグ」表示からのみ漏れる程度の影響に留まる。
LEAGUE_ALLOWLIST: dict[tuple[str, str], dict] = {
    ("イギリス", "プレミアリーグ"): {"name": "プレミアリーグ", "country_code": "eng", "country_ja": "イングランド"},
    # 2026-09-01 実データで検証済み(セルティック・レンジャーズ等のスコットランド
    # 勢のみが該当することを確認)。
    ("イギリス", "プレミアシップ"): {"name": "スコティッシュ・プレミアシップ", "country_code": "sco", "country_ja": "スコットランド"},
    ("イギリス", "FAカップ"): {"name": "FAカップ", "country_code": "eng", "country_ja": "イングランド"},  # 要検証(該当試合が未観測)
    # 2026-09-01 実データ検証で発覚: goal.com側は"EFLカップ"ではなく
    # "EFL カップ"(EFLとカップの間に半角スペース)表記だった。
    ("イギリス", "EFL カップ"): {"name": "EFLカップ", "country_code": "eng", "country_ja": "イングランド"},
    # 2026-09-01 実データで確認: スコットランドのリーグカップ(EFLカップに相当)は
    # "リーグカップ"という名前で、該当試合は全てスコットランド勢だった。
    # 2026-09-16発覚: 同じ("イギリス","リーグカップ")キーはイングランドの
    # EFLトロフィー(リーグ1/2クラブ+プレミア/チャンピオンシップ下部組織が
    # 参加するカップ戦)にも使われており、対戦相手が必ず「〇〇アカデミー」
    # 等の非トップチーム名になる試合だけで判別しようとしたが、両者とも
    # 下部組織を挟まない一回戦もあり判別しきれないと判明。
    # 2026-09-24 ユーザー指示によりallowlistから除外し非表示化(EFLトロフィー
    # の試合が「EFLリーグ1」等と誤認されるほど紛らわしいため)。JP選手の
    # 所属クラブが絡む試合はhas_jp_club経由で個別ヒットするので実害なし。
    ("イギリス", "スコティッシュカップ"): {"name": "スコティッシュカップ", "country_code": "sco", "country_ja": "スコットランド"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    # 2026-09-08 発覚: LEAGUE_ALLOWLIST未登録のため国表示がフォールバックで
    # goal.com生表記の"イギリス"のままになっていたバグを修正。
    ("イギリス", "EFL チャンピオンシップ"): {"name": "EFLチャンピオンシップ", "country_code": "eng", "country_ja": "イングランド"},
    # 2026-09-16実データで確認。カラバオカップ=EFLカップの通称(スポンサー名)。
    ("イギリス", "カラバオカップ"): {"name": "カラバオカップ", "country_code": "eng", "country_ja": "イングランド"},
    # 2026-09-16 ユーザー指示: "イギリス"という曖昧な表記はイングランドに含める
    # (未登録の"イギリス"大会がフォールバックした場合も含む。_area_to_country_ja参照)。
    ("スペイン", "ラ・リーガ"): {"name": "ラ・リーガ", "country_code": "esp", "country_ja": "スペイン"},
    ("スペイン", "コパ・デル・レイ"): {"name": "コパ・デル・レイ", "country_code": "esp", "country_ja": "スペイン"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    ("ドイツ", "ブンデスリーガ"): {"name": "ブンデスリーガ", "country_code": "ger", "country_ja": "ドイツ"},
    # 2026-09-01 実データで検証済み(プロイセン・ミュンスター等の実際の
    # DFBポカール出場クラブで確認)。
    ("ドイツ", "DFBポカール"): {"name": "DFBポカール", "country_code": "ger", "country_ja": "ドイツ"},
    ("イタリア", "セリエ A"): {"name": "セリエA", "country_code": "ita", "country_ja": "イタリア"},
    # 2026-09-01 実データで検証済み(ヴィチェンツァ・カターニャ等の実際の
    # コッパ・イタリア出場クラブで確認)。
    ("イタリア", "コッパ・イタリア"): {"name": "コッパ・イタリア", "country_code": "ita", "country_ja": "イタリア"},
    ("フランス", "リーグ・アン"): {"name": "リーグ・アン", "country_code": "fra", "country_ja": "フランス"},
    ("フランス", "クープ・ド・フランス"): {"name": "クープ・ド・フランス", "country_code": "fra", "country_ja": "フランス"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    ("オランダ", "エールディビジ"): {"name": "エールディヴィジ", "country_code": "ned", "country_ja": "オランダ"},
    ("オランダ", "KNVBベーカー"): {"name": "KNVBベーカー", "country_code": "ned", "country_ja": "オランダ"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    ("ポルトガル", "リガポルトガル"): {"name": "リーガ・ポルトガル", "country_code": "por", "country_ja": "ポルトガル"},
    ("ポルトガル", "ポルトガルカップ"): {"name": "ポルトガルカップ", "country_code": "por", "country_ja": "ポルトガル"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    ("ベルギー", "ジュピラー･プロリーグ"): {"name": "ベルギー・プロリーグ", "country_code": "bel", "country_ja": "ベルギー"},
    ("ベルギー", "ベルギーカップ"): {"name": "ベルギーカップ", "country_code": "bel", "country_ja": "ベルギー"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    ("トルコ", "スーパーリグ"): {"name": "スュペル・リグ", "country_code": "tur", "country_ja": "トルコ"},
    ("トルコ", "トルコカップ"): {"name": "トルコカップ", "country_code": "tur", "country_ja": "トルコ"},  # 要検証(該当試合が未観測、開催時期が遅いため)
    # 2026-09-08 実データで確認: goal.com側の表記は"チャンピオンズ"と"リーグ"の
    # 間に半角スペースが入る。areaは参加国を問わず"International"。
    # 2026-09-16発覚: その後goal.com側の表記が"UEFAチャンピオンズリーグ"に
    # 変わっており、旧キーは一致しなくなっていた(country_jaがフォールバックで
    # "International"のまま表示される事故)。新表記のキーを追加。
    # country_jaはCL/EL/ECLとも"UEFA"に統一する(2026-09-16ユーザー指示)。
    ("International", "チャンピオンズ リーグ"): {"name": "チャンピオンズリーグ", "country_code": "uefa", "country_ja": "UEFA"},
    ("International", "UEFAチャンピオンズリーグ"): {"name": "チャンピオンズリーグ", "country_code": "uefa", "country_ja": "UEFA"},
    # 2026-09-08 実データで確認(2026-09-17開幕分)。
    ("International", "ヨーロッパリーグ"): {"name": "ヨーロッパリーグ", "country_code": "uefa", "country_ja": "UEFA"},
    ("International", "UEFAヨーロッパリーグ"): {"name": "ヨーロッパリーグ", "country_code": "uefa", "country_ja": "UEFA"},
    # 2026-09-08 実データで確認(2026-10-16開幕分)。新表記は未観測のため
    # 旧キーのみ("UEFAカンファレンスリーグ"等に変わっている可能性、要検証)。
    ("International", "ヨーロッパカンファレンス・リーグ"): {"name": "カンファレンスリーグ", "country_code": "uefa", "country_ja": "UEFA"},
    # 2026-09-08 発覚: 未登録のためフォールバックでgoal.com生表記の
    # "アメリカ合衆国"がそのまま使われていた(他リーグの短縮表記と不一致)。
    # さらにMLSは米国・カナダのクラブが混在するため、country_jaは
    # _MULTI_COUNTRY_LEAGUESの仕組みでJPクラブ自身の国名を優先する
    # (このデフォルト値は所属JPクラブが無い試合のみに使われる)。
    ("アメリカ合衆国", "MLS"): {"name": "MLS", "country_code": "usa", "country_ja": "アメリカ"},
    # 2026-09-16 ユーザー指示で非表示対象に追加(country_code="srb"をdata.tsの
    # HIDDEN_COUNTRY_CODESに登録)。未登録のままだとcountry_code=""になり
    # country_codeベースの非表示フィルタが効かないため、まず登録が必要。
    ("セルビア", "スーペルリーガ"): {"name": "スーペルリーガ", "country_code": "srb", "country_ja": "セルビア"},
    # 2026-10-05 ユーザー指示でJリーグタブ(/jleague)用に追加。country_code="jpn"
    # の試合はトップページ等の海外組一覧から除外し、Jリーグタブにのみ表示する。
    # 2026-10-05 実データで確認(J1は10/10・10/17、ルヴァンは9/2〜10/14分)。
    ("日本", "J1リーグ"): {"name": "J1リーグ", "country_code": "jpn", "country_ja": "日本"},
    ("日本", "J2リーグ"): {"name": "J2リーグ", "country_code": "jpn", "country_ja": "日本"},
    ("日本", "J3リーグ"): {"name": "J3リーグ", "country_code": "jpn", "country_ja": "日本"},
    ("日本", "ヤマザキビスケット ルヴァンカップ"): {"name": "ルヴァンカップ", "country_code": "jpn", "country_ja": "日本"},
}

# goal.com側の大会名だけでは特定できない大会を、大会ID(見出しリンク末尾)で
# 判定する。LEAGUE_ALLOWLISTより優先。
# 天皇杯はgoal.com上で大会名が"カップ"(area="日本")とだけ表記されており、
# 皇后杯等の別大会が同じ表記で現れても混ざらないようIDで固定する
# (2026-10-05 8/19・8/26・9/23・10/7の4日分で同一IDを確認)。
COMPETITION_ID_ALLOWLIST: dict[str, dict] = {
    "eitf7hulqfv1clb7toewkil24": {"name": "天皇杯", "country_code": "jpn", "country_ja": "日本"},
    # 2026-11-23 発覚: goal.comはスコティッシュカップとイングランドFAカップの両方を
    # (area="イギリス", 大会名="FAカップ")と表記し、スコットランド勢の試合がイングランドの
    # FAカップとして表示されていた。大会IDで区別する。
    "8kt53kt3mfo29gldhkl05u25b": {"name": "スコティッシュカップ", "country_code": "sco", "country_ja": "スコットランド"},
    "2hj3286pqov1g1g59k2t2qcgm": {"name": "FAカップ", "country_code": "eng", "country_ja": "イングランド"},
}

# LEAGUE_ALLOWLISTのcountry_jaはリーグ単位の固定値だが、これらのリーグは
# 複数国のクラブが混在するため単一の国名では不正確になりうる(例:
# MLSはバンクーバー・ホワイトキャップス等カナダのクラブも参加)。該当リーグの
# 試合はJPクラブ自身のcountry_ja(jp_clubs.json由来、API-Footballで
# クラブ単位に正しく解決済み)があればそちらを優先する。
_MULTI_COUNTRY_LEAGUES = {"MLS"}

# goal.com側の表記がサッカーキング側(jp_clubs.jsonのteam_name_ja)と
# 一致しないクラブの個別対応(判明したものから追加)。
NAME_OVERRIDES: dict[str, str] = {
    "ロサンゼルス・ギャラクシー": "LAギャラクシー",
}

# _apply_yahoo_england_divisions用。Yahoo!スポーツ側の略称表記
# ("・C"="City"、無印="United"省略等)がサッカーキング側のteam_name_ja
# と異なるクラブの個別吸収(2026-09-09新設、resolve_jp_clubs.pyの
# YAHOO_CLUB_JA_ALIASESと同じ対応関係)。
YAHOO_ENGLAND_CLUB_JA_ALIASES: dict[str, str] = {
    "ハル・シティ": "ハルC",
    "コヴェントリー": "コベントリーC",
    "クイーンズ・パーク・レンジャーズ": "クイーンズパーク",
}
YAHOO_DIVISIONS_PATH = DATA_DIR / "england_divisions.json"

# LEAGUE_ALLOWLIST(トップリーグ+主要カップ)以外で、前方一致/後方一致の
# フォールバックを許可してよいと確認済みの2部相当リーグ。ここに無い
# リーグ(FAカップ予選、USLチャンピオンシップ等)は無関係な下部/海外
# アマチュアクラブが紛れやすく、"イプスウィッチワンダラーズ"が
# "イプスウィッチ"に、"バーミンガムレギオン"が"バーミンガム"に誤って
# 一致する事故が実際に起きたため、完全一致のみ許可する。
_FUZZY_TRUSTED_LEAGUES = {
    "EFL チャンピオンシップ", "2. ブンデスリーガ", "ラ・リーガ 2部",
    "プリメーラ･ナシオナル", "チャレンジャー・プロ・リーグ", "トゥヴェーデディビジー",
    "アルスヴェンスカン",
    "スーパーリーガ", "MLS", "カナディアンチャンピオンシップ",
}

HEADER_RE = re.compile(
    r'fco-competition-section__header-name">([^<]+)</span>'
    r'<span class="fco-competition-section__header-area">([^<]+)</span>'
)
# 見出しリンク(<a class="fco-competition-section__header" href=".../{大会ID}">)。
# HEADER_REの直前にあるため、各見出しから後方に最も近いものを採用する。
HEADER_ID_RE = re.compile(r'fco-competition-section__header" href="[^"]*/([^"/]+)"')
_HEADER_ID_LOOKBEHIND = 2000
MATCH_RE = re.compile(
    r'data-match-id="([^"]+)" data-match-status="([^"]+)">.*?'
    r'data-team-id="([^"]+)">.*?fco-full-name">([^<]+)</div>'
    r'<div class="fco-team-name fco-code-name">([^<]+)</div>'
    r'<div class="fco-team-cards" data-side="team-a">.*?</div></div>'
    r'(?:<div class="fco-team-score" data-side="team-a"><div class="fco-team-score__value">(\d+)</div></div>)?.*?'
    r'data-team-id="([^"]+)">.*?fco-full-name">([^<]+)</div>'
    r'<div class="fco-team-name fco-code-name">([^<]+)</div>'
    r'<div class="fco-team-cards" data-side="team-b">.*?</div></div>'
    r'(?:<div class="fco-team-score" data-side="team-b"><div class="fco-team-score__value">(\d+)</div></div>)?',
    re.S,
)
LD_JSON_RE = re.compile(
    r'<script type="application/ld\+json"[^>]*>(\{[^<]*?"SportsEvent"[^<]*?\})</script>'
)

_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    elapsed = time.monotonic() - _last_request_at
    wait = _MIN_INTERVAL_SEC - elapsed
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def _normalize_name(name: str) -> str:
    name = unicodedata.normalize("NFKC", name)
    for ch in "・＝=･-　 ":
        name = name.replace(ch, "")
    return name.strip().lower()


def _fetch_day(day: date) -> str:
    url = BASE_URL.format(date=day.isoformat())
    _throttle()
    resp = requests.get(url, headers=REQUEST_HEADERS, timeout=20)
    resp.raise_for_status()
    return resp.text


def _parse_day(html: str) -> list[dict]:
    headers = []
    for m in HEADER_RE.finditer(html):
        id_matches = HEADER_ID_RE.findall(html, max(0, m.start() - _HEADER_ID_LOOKBEHIND), m.start())
        headers.append((m.start(), m.group(1), m.group(2), id_matches[-1] if id_matches else ""))
    header_positions = [h[0] for h in headers]

    ld_by_id: dict[str, dict] = {}
    for m in LD_JSON_RE.finditer(html):
        try:
            block = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        # 2026-12: goal.com側がSportsEvent単体ブロックの並びから、
        # ItemList(itemListElement[].item がSportsEvent)1ブロックへ変更。両形式に対応。
        if isinstance(block, dict) and block.get("@type") == "ItemList":
            events = [
                el.get("item") for el in block.get("itemListElement", []) if isinstance(el, dict)
            ]
        else:
            events = [block]
        for ev in events:
            if not isinstance(ev, dict) or not isinstance(ev.get("url"), str):
                continue
            slug = urllib.parse.unquote(ev["url"].rstrip("/").split("/")[-1])
            ld_by_id[slug] = ev

    matches = []
    for m in MATCH_RE.finditer(html):
        (
            match_id, status, team_a_id, name_a, code_a, home_score,
            team_b_id, name_b, code_b, away_score,
        ) = m.groups()

        idx = _bisect_right(header_positions, m.start()) - 1
        league_name, area, competition_id = headers[idx][1:] if idx >= 0 else ("", "", "")

        ld = ld_by_id.get(match_id)
        matches.append(
            {
                "match_id": match_id,
                "status": status,
                "area": area,
                "league_name": league_name,
                "competition_id": competition_id,
                "home_team_id": team_a_id,
                "home_team": name_a,
                "home_code": code_a,
                "home_score": int(home_score) if home_score is not None else None,
                "away_team_id": team_b_id,
                "away_team": name_b,
                "away_code": code_b,
                "away_score": int(away_score) if away_score is not None else None,
                "kickoff_utc": ld["startDate"] if ld else None,
                "venue": (ld.get("location") or {}).get("name") if ld else None,
                "home_logo": (ld.get("homeTeam") or {}).get("logo") if ld else None,
                "away_logo": (ld.get("awayTeam") or {}).get("logo") if ld else None,
            }
        )
    return matches


def _bisect_right(a: list[int], x: int) -> int:
    lo, hi = 0, len(a)
    while lo < hi:
        mid = (lo + hi) // 2
        if x < a[mid]:
            hi = mid
        else:
            lo = mid + 1
    return lo


_MIN_SUBSTRING_MATCH_LEN = 3

# 育成年代・リザーブ・女子チームなど、トップチームと紛らわしい名前を
# 部分一致で誤って拾わないよう除外する(例: "トッテナムホットスパー
# アカデミー"や"レアル・ソシエダB"、"ヨングPSV"がトップチームの
# "トッテナム"/"レアル・ソシエダ"/"PSV"に部分一致してしまう事故があった)。
_NON_FIRST_TEAM_KEYWORDS = (
    "アカデミー", "ヨング", "フラウエン", "レディース", "女子", "ユース",
    "リザーブ", "リザーヴ", "TFF", "ウィメン", "女性", "WSL", "women", "Women",
    "ダーム",  # スウェーデン語で女性を意味する接頭辞(例: ダームアルスヴェンスカン)
    # 2026-10-01発覚: スペイン女子1部"リーガF"とドイツ女子カップ"DFB Pokal Frauen"
    # が素通りし、レアルソシエダ等の女子チームの試合が久保建英らの試合として
    # 表示されていた(チーム名側も"レアルソシエダ"のように女子表記が無い場合がある)。
    "リーガF", "Frauen", "フェメニーノ", "フェメニーナ", "Femenino", "Femenina",
    "フェミニン", "Féminine", "フェミニーレ", "Femminile",
)
_NON_FIRST_TEAM_SUFFIX_RE = re.compile(r"(B|II|U1[0-9]|U2[0-9])$")

# FAカップ予選のような大会名に"予選"を含む競技は、非リーグ所属の
# アマチュアクラブが大量に参加し、たまたま対象クラブと紛らわしい名前
# ("イプスウィッチワンダラーズ"が"イプスウィッチ"に前方一致する等)を
# 持つことが多いため、この種の大会では前方一致/後方一致の
# フォールバックを無効化し、完全一致のみ許可する。
_FUZZY_UNSAFE_COMPETITION_RE = re.compile(r"予選")

# 前方一致/後方一致では区別できない無関係チームの個別除外(判明したものから
# 追加)。2026-09-06発覚: ベルギー2部相当"チャレンジャー・プロ・リーグ"に
# 実在する"Lierse Kempenzonen"の日本語表記"リールセケンペンゾーネン"が、
# "リール"(Lille, フランス)の前方一致に誤ってヒットし、上田綺世の試合日程に
# 無関係なベルギーの試合が紛れ込んでいた。
_FUZZY_EXCLUDE_NAMES = {
    "リールセケンペンゾーネン",
    # 2026-09-09発覚: スコットランドの"レンジャーズ"(Rangers FC)が、
    # イングランド"クイーンズ・パーク・レンジャーズ"(QPR)の後方一致に
    # 誤ってヒットしていた。area="イギリス"はイングランド/スコットランド
    # 両方を許容するエイリアスのため国名の突き合わせでは防げず、
    # 斉藤光毅(QPR)の試合日程にレンジャーズが出場する無関係な
    # スコットランドの試合が大量に紛れ込んでいた。
    "レンジャーズ",
    # 2026-10-18発覚: ノルウェーの"リールストロム"(Lillestrøm)がヨーロッパ
    # リーグ(area="International"で国名の突き合わせが素通り)で"リール"の
    # 前方一致にヒットし、上田綺世の試合日程に紛れ込んでいた。
    "リールストロム",
}

# goal.comの"area"(国名表記)は、jp_clubs.jsonのcountry_jaと表記が
# 微妙に異なる場合がある(例: MLSの試合は"アメリカ合衆国"、イングランド
# 下部組織の大会は"イギリス"表記)。完全一致以外に許容してよい同義語。
# "International"は欧州カップ戦(チャンピオンズリーグ等)で、参加国を
# 問わず出現するため無条件で許容する。
_AREA_COUNTRY_ALIASES: dict[str, set[str]] = {
    "アメリカ合衆国": {"アメリカ", "カナダ"},
    "イギリス": {"イングランド", "スコットランド"},
}


def _area_matches_country(area: str, country_ja: str) -> bool:
    if area == country_ja or area == "International":
        return True
    return country_ja in _AREA_COUNTRY_ALIASES.get(area, set())


def _is_first_team_name(name: str) -> bool:
    name_lower = name.lower()
    if any(kw.lower() in name_lower for kw in _NON_FIRST_TEAM_KEYWORDS):
        return False
    return not _NON_FIRST_TEAM_SUFFIX_RE.search(name)


def _find_club(
    name: str, club_by_norm_name: dict[str, dict], *, allow_fuzzy: bool, area: str
) -> dict | None:
    if not _is_first_team_name(name):
        return None
    if name in _FUZZY_EXCLUDE_NAMES:
        return None
    name_norm = _normalize_name(name)
    exact = club_by_norm_name.get(name_norm)
    if exact is not None:
        # 2026-09-07発覚: コスタリカのクラブ"Cariari"がイタリアの
        # "Cagliari"(カリアリ)と同じカタカナ表記になり、名前だけの
        # 完全一致では区別できず菅原由勢(カリアリ/セリエA)の試合日程に
        # 無関係なコスタリカの試合が紛れ込んでいた。国名の突き合わせで防ぐ。
        if _area_matches_country(area, exact["country_ja"]):
            return exact
        return None
    if not allow_fuzzy:
        return None
    # サッカーキング側が短縮表記("コヴェントリー")、goal.com側が正式名称
    # ("コヴェントリー・シティ")のような表記差を前方一致/後方一致で吸収する。
    # 任意位置の部分一致だと"パルマ"が"ラスパルマス"に誤って一致するなど
    # 無関係なクラブを拾ってしまうため、前方一致・後方一致のみに限定する。
    for club_norm, club in club_by_norm_name.items():
        shorter, longer = sorted([club_norm, name_norm], key=len)
        if len(shorter) < _MIN_SUBSTRING_MATCH_LEN:
            continue
        if longer.startswith(shorter) or longer.endswith(shorter):
            if _area_matches_country(area, club["country_ja"]):
                return club
    return None


def _update_history(new_matches: list[dict]) -> None:
    """確定済み(RESULT)の試合をfixtures_history.jsonに追記蓄積する。

    fixtures.jsonは直近±1週間しか保持しないため、過去の試合結果を
    長期表示するには別ファイルに蓄積するしかない。fixture_idでupsert
    (再取得のたびスコア確定等で内容が更新されうるため上書き)し、
    HISTORY_RETENTION_DAYSより古い試合は保存時に間引く。
    """
    existing: dict[str, dict] = {}
    if HISTORY_PATH.exists():
        try:
            existing_data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing_data = {}
        for m in existing_data.get("matches", []):
            fixture_id = m.get("fixture_id")
            if fixture_id is None or "kickoff_utc" not in m:
                continue  # 不正なレコードだけスキップし、他の蓄積分は保持する
            existing[fixture_id] = m

    for m in new_matches:
        if m["status"] == "RESULT":
            existing[m["fixture_id"]] = m

    cutoff = datetime.now(timezone.utc) - timedelta(days=HISTORY_RETENTION_DAYS)
    kept = [m for m in existing.values() if datetime.fromisoformat(m["kickoff_utc"]) >= cutoff]
    kept.sort(key=lambda m: m["kickoff_utc"])

    HISTORY_PATH.write_text(
        json.dumps({"matches": kept}, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _apply_yahoo_england_divisions(clubs: list[dict]) -> None:
    """jp_clubs.json由来のleague_nameを、Yahoo!スポーツの現行シーズン
    順位表(data/england_divisions.json)で上書きする(イングランドのみ)。

    jp_clubs.jsonのleague_nameはresolve_jp_clubs.py(手動実行)を再実行
    しない限り更新されないが、こちらは6時間おきに自動実行されるため、
    昇降格が起きてもresolve_jp_clubs.pyの手動再実行を待たずに反映できる
    (2026-09-09新設)。england_divisions.jsonが無い/古い場合は
    jp_clubs.json側の値をそのまま使う。
    """
    if not YAHOO_DIVISIONS_PATH.exists():
        return
    yahoo_data = json.loads(YAHOO_DIVISIONS_PATH.read_text(encoding="utf-8"))
    divisions: dict[str, str] = {}
    for name in yahoo_data.get("premier_league", []):
        divisions[_normalize_name(name)] = "プレミアリーグ"
    for name in yahoo_data.get("championship", []):
        divisions[_normalize_name(name)] = "チャンピオンシップ"
    if not divisions:
        return

    for club in clubs:
        if club.get("country_ja") != "イングランド" and club.get("country_code") != "eng":
            continue
        ja = YAHOO_ENGLAND_CLUB_JA_ALIASES.get(club["team_name_ja"], club["team_name_ja"])
        norm = _normalize_name(ja)
        division = divisions.get(norm)
        if division is None:
            for yahoo_norm, d in divisions.items():
                if len(yahoo_norm) < 3:
                    continue
                if norm.startswith(yahoo_norm) or norm.endswith(yahoo_norm):
                    division = d
                    break
        if division is not None and division != club["league_name"]:
            print(f"  Yahoo順位表で更新: {club['team_name_ja']} {club['league_name']} -> {division}")
            club["league_name"] = division


def main() -> None:
    if not CLUBS_PATH.exists():
        print(f"{CLUBS_PATH} が見つかりません。先に resolve_jp_clubs.py を実行してください。", file=sys.stderr)
        sys.exit(1)

    clubs_data = json.loads(CLUBS_PATH.read_text(encoding="utf-8"))
    clubs = clubs_data["clubs"]
    _apply_yahoo_england_divisions(clubs)
    club_by_norm_name: dict[str, dict] = {}
    for c in clubs:
        ja_name = NAME_OVERRIDES.get(c["team_name_ja"], c["team_name_ja"])
        club_by_norm_name[_normalize_name(ja_name)] = c

    matches_by_team: dict[int, list[dict]] = {c["team_id"]: [] for c in clubs}
    all_matches: list[dict] = []
    seen_match_ids: set[str] = set()

    today = date.today()
    for offset in range(-DAYS_BEHIND, DAYS_AHEAD):
        day = today + timedelta(days=offset)
        try:
            html = _fetch_day(day)
        except requests.RequestException as exc:
            print(f"警告: {day.isoformat()}分の取得に失敗しました: {exc}", file=sys.stderr)
            continue

        for raw in _parse_day(html):
            if raw["match_id"] in seen_match_ids:
                continue
            if raw["kickoff_utc"] is None:
                continue  # JSON-LDと突き合わせられなかった試合はスキップ
            seen_match_ids.add(raw["match_id"])

            if not _is_first_team_name(raw["league_name"]):
                continue  # 女子リーグ・育成年代リーグ自体を丸ごと除外

            league_info = COMPETITION_ID_ALLOWLIST.get(raw["competition_id"]) or LEAGUE_ALLOWLIST.get(
                (raw["area"], raw["league_name"])
            )
            allow_fuzzy = league_info is not None or raw["league_name"] in _FUZZY_TRUSTED_LEAGUES

            home_club = _find_club(raw["home_team"], club_by_norm_name, allow_fuzzy=allow_fuzzy, area=raw["area"])
            away_club = _find_club(raw["away_team"], club_by_norm_name, allow_fuzzy=allow_fuzzy, area=raw["area"])
            has_jp_club = home_club is not None or away_club is not None

            if league_info is None and not has_jp_club:
                continue

            jp_players = []
            for club in (home_club, away_club):
                if club:
                    jp_players.extend(
                        {"name": p["name"], "team_id": club["team_id"]} for p in club["players"]
                    )

            if league_info is not None:
                league_name = league_info["name"]
                country_code = league_info["country_code"]
                country_ja = league_info["country_ja"]
            else:
                league_name = raw["league_name"]
                country_code = ""
                # 2026-09-16 ユーザー指示: goal.com側の"イギリス"という曖昧な
                # area表記は、LEAGUE_ALLOWLIST未登録のフォールバック時も
                # イングランドとして扱う。
                country_ja = "イングランド" if raw["area"] == "イギリス" else raw["area"]

            if league_name in _MULTI_COUNTRY_LEAGUES:
                jp_club_for_country = home_club or away_club
                if jp_club_for_country is not None:
                    country_code = jp_club_for_country["country_code"]
                    country_ja = jp_club_for_country["country_ja"]

            match = {
                "fixture_id": raw["match_id"],
                "kickoff_utc": raw["kickoff_utc"],
                "venue": raw["venue"],
                "league_name": league_name,
                "country_code": country_code,
                "country_ja": country_ja,
                "round": None,
                "status": raw["status"],
                "home_team_id": raw["home_team_id"],
                "home_team": raw["home_team"],
                "home_logo": raw["home_logo"],
                "home_score": raw["home_score"],
                "away_team_id": raw["away_team_id"],
                "away_team": raw["away_team"],
                "away_logo": raw["away_logo"],
                "away_score": raw["away_score"],
                "jp_players": jp_players,
            }
            all_matches.append(match)

            for club in (home_club, away_club):
                if club:
                    matches_by_team[club["team_id"]].append(match)

    if not all_matches:
        # goal.com側の構造変更等で全件取れなかった場合。既存fixtures.jsonを
        # 空で上書きせず、ワークフローを失敗させて通知(GitHubの失敗メール)に乗せる。
        print("エラー: 試合を1件も取得できませんでした(goal.comの構造変更の可能性)。", file=sys.stderr)
        sys.exit(1)

    all_matches.sort(key=lambda m: m["kickoff_utc"])

    fixtures_by_club = []
    for club in clubs:
        fixtures_by_club.append(
            {
                "team_id": club["team_id"],
                "team_name": club["team_name"],
                "logo": club["logo"],
                "league_name": club["league_name"],
                "players": club["players"],
                "matches": sorted(matches_by_team[club["team_id"]], key=lambda m: m["kickoff_utc"]),
            }
        )

    output = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "clubs": fixtures_by_club,
        "matches": all_matches,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    _update_history([m for m in all_matches if m["jp_players"]])
    jp_count = sum(1 for m in all_matches if m["jp_players"])
    unmatched_clubs = [c["team_name_ja"] for c in clubs if not matches_by_team[c["team_id"]]]
    print(
        f"完了: 全{len(all_matches)}試合(うち日本人選手所属{jp_count}試合)を "
        f"{OUTPUT_PATH} に出力しました。"
    )
    if unmatched_clubs:
        print(f"注意: {DAYS_AHEAD}日以内に試合が見つからなかったクラブ({len(unmatched_clubs)}件): {unmatched_clubs}")


if __name__ == "__main__":
    main()
