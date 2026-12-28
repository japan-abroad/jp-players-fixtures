"""選手一覧のクラブ名をクラブ情報(ID・国・リーグ・ロゴ)に対応づけてjp_clubs.jsonを作る。

一度解決したクラブはdata/team_id_cache.jsonに保存して再利用する
(team_idはページURLに使っているので変えない)。未解決の新しいクラブは
goal.comの前後数週間の日程ページから、チーム名(日本語)の完全一致で探す。
見つからないクラブはキャッシュせず、次回の実行で再び探す。

2026-12-28: API-Footballのアカウント停止を受けてgoal.comへ置き換えた。

使い方:
    python resolve_jp_clubs.py
"""

import hashlib
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import requests

import scrape_goal_fixtures as goal
from config import COUNTRY_JA, COUNTRY_TOP_LEAGUE_JA

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PLAYERS_PATH = DATA_DIR / "soccerking_players.json"
CACHE_PATH = DATA_DIR / "team_id_cache.json"
OUTPUT_PATH = DATA_DIR / "jp_clubs.json"
# soccer-king.jpの一覧ページに掲載が間に合っていない選手を補うための
# 手動追加リスト(2026-09-06新設)。移籍報道が出てから同ページに反映
# されるまでにタイムラグがあり、佐藤龍之介(バレンシア加入)が
# 2026-09-06時点で未掲載だったことが発端。各エントリは複数の一次
# 報道で移籍を確認したうえで追加すること。
MANUAL_PLAYERS_PATH = DATA_DIR / "manual_players.json"

# scrape_gekisaka_players.py(ゲキサカ「海外組ガイド」、主要7リーグのみ)の
# 出力。soccer-kingより移籍反映が速い傾向があり、2026-09-06に佐藤龍之介
# (バレンシア)ほか2名の掲載漏れを補完できることを確認したため、
# 自動突合する第2ソースとして追加(2026-09-06)。
GEKISAKA_PLAYERS_PATH = DATA_DIR / "gekisaka_players.json"

# ゲキサカ側のクラブ表記が中黒有無・「ヴ/ビ」表記ゆれの正規化だけでは
# soccer-king側の既存クラブ名に一致しない既知のケース。ゲキサカのクラブ名
# (表記そのまま) -> soccer-king側の既存club_name_ja。ここで解決できれば
# 別クラブとして重複登録されるのを防げる(2026-09-06発覚: "アントワープ"が
# 正規化しても"ロイヤル・アントワープ"と一致せず、同じチームが2件の
# クラブとして重複表示される事故があった)。
GEKISAKA_CLUB_JA_ALIASES: dict[str, str] = {
    "アントワープ": "ロイヤル・アントワープ",
    "アストン・ビラ": "アストン・ヴィラ",
    "コベントリー": "コヴェントリー",
    "ル・アーブル": "ル・アーヴル",
    "ルーベン": "ルーヴェン",
    "ソシエダ": "レアル・ソシエダ",
}

# soccer-king側に該当クラブがそもそも存在しない場合の、ゲキサカのクラブ名
# (表記そのまま) -> 英語名(キャッシュのキーになる)。
GEKISAKA_CLUB_EN_OVERRIDES: dict[str, str] = {
    "サンジロワーズ": "Union Saint-Gilloise",
    "シャルルロワ": "Charleroi",
    "バレンシア": "Valencia",
}


def _normalize_club_ja(name: str) -> str:
    for ch in "・ ":
        name = name.replace(ch, "")
    return name


def _load_json(path: Path, fallback):
    if not path.exists():
        return fallback
    return json.loads(path.read_text(encoding="utf-8"))


def _save_cache(cache: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


# goal.comの国名表記がCOUNTRY_JAと異なるもの
_AREA_TO_COUNTRY_JA = {"アメリカ合衆国": "アメリカ"}
_CUP_RE = re.compile(r"カップ|ポカール|杯|クープ|コパ|コッパ|ベーカー|シールド|親善|フレンドリー")
# API-FootballのIDと衝突しないよう、新規クラブのIDはこれ以上にする
_NEW_ID_BASE = 10_000_000
_SEARCH_DAYS = 45


def _new_team_id(name_en: str) -> int:
    return _NEW_ID_BASE + int(hashlib.sha1(name_en.encode("utf-8")).hexdigest()[:6], 16)


def _club_info(raw: dict, side: str) -> dict | None:
    """goal.comの1試合から国内の所属国・リーグが分かる場合だけクラブ情報を返す。"""
    area, competition = raw["area"], raw["league_name"]
    logo = raw.get(f"{side}_logo")
    if area == "International" or not logo or not goal._is_first_team_name(competition):
        return None
    allowed = goal.COMPETITION_ID_ALLOWLIST.get(raw["competition_id"]) or goal.LEAGUE_ALLOWLIST.get(
        (area, competition)
    )
    if allowed:
        country_ja = allowed["country_ja"]
    elif area == "イギリス":
        return None  # イングランドかスコットランドか区別できない
    else:
        country_ja = _AREA_TO_COUNTRY_JA.get(area, area)
    english = next((en for en, ja in COUNTRY_JA.items() if ja == country_ja), None)
    if english is None:
        return None
    is_league = not _CUP_RE.search(competition)
    if is_league:
        league_name = allowed["name"] if allowed else competition
    else:
        league_name = COUNTRY_TOP_LEAGUE_JA.get(country_ja, country_ja)
    return {
        "logo": logo,
        "country_code": english[:3].lower(),
        "country_ja": country_ja,
        "league_name": league_name,
        "is_league": is_league,
    }


def _search_goal(club_names: list[str]) -> dict[str, dict]:
    """club_names(日本語)を日程ページから探し、{クラブ名: クラブ情報}を返す。"""
    targets = {goal._normalize_name(goal.NAME_OVERRIDES.get(n, n)): n for n in club_names}
    found: dict[str, list[dict]] = {}
    today = date.today()
    # 今日に近い日から順に調べ、全クラブのリーグ戦が見つかったら打ち切る
    for offset in sorted(range(-_SEARCH_DAYS, _SEARCH_DAYS + 1), key=abs):
        try:
            html = goal._fetch_day(today + timedelta(days=offset))
        except requests.RequestException as exc:
            print(f"    日程ページの取得に失敗: {exc}", file=sys.stderr)
            continue
        for raw in goal._parse_day(html):
            for side in ("home", "away"):
                club_ja = targets.get(goal._normalize_name(raw[f"{side}_team"]))
                info = club_ja and _club_info(raw, side)
                if info:
                    found.setdefault(club_ja, []).append(info)
        if all(any(i["is_league"] for i in found.get(n, [])) for n in club_names):
            break

    result = {}
    for club_ja, infos in found.items():
        # 別の国の同名クラブ(カリアリ等)が混ざる場合は自動で決めない
        countries = sorted({i["country_ja"] for i in infos})
        if len(countries) > 1:
            print(f"  要確認: {club_ja} が複数の国で見つかりました: {countries}", file=sys.stderr)
            continue
        best = next((i for i in infos if i["is_league"]), infos[0])
        result[club_ja] = {k: v for k, v in best.items() if k != "is_league"}
    return result


YAHOO_DIVISIONS_PATH = DATA_DIR / "england_divisions.json"

# scrape_england_divisions.pyが取得するYahoo!スポーツ側のチーム表記は、
# 略称("・C"="City"、無印="United"省略等)がサッカーキング側の表記
# (team_name_ja)と異なる場合がある。正規化(・とスペースを除去)だけでは
# 一致しないクラブをここで個別に吸収する(2026-09-09新設)。
YAHOO_CLUB_JA_ALIASES: dict[str, str] = {
    "ハル・シティ": "ハルC",
    "コヴェントリー": "コベントリーC",
    "クイーンズ・パーク・レンジャーズ": "クイーンズパーク",
}

_yahoo_divisions_cache: dict[str, str] | None = None


def _load_yahoo_divisions() -> dict[str, str]:
    """{正規化済みチーム名: ディビジョン名}の辞書を返す(1プロセス内でキャッシュ)。"""
    global _yahoo_divisions_cache
    if _yahoo_divisions_cache is not None:
        return _yahoo_divisions_cache
    if not YAHOO_DIVISIONS_PATH.exists():
        _yahoo_divisions_cache = {}
        return _yahoo_divisions_cache
    data = json.loads(YAHOO_DIVISIONS_PATH.read_text(encoding="utf-8"))
    mapping: dict[str, str] = {}
    for name in data.get("premier_league", []):
        mapping[_normalize_club_ja(name)] = "プレミアリーグ"
    for name in data.get("championship", []):
        mapping[_normalize_club_ja(name)] = "チャンピオンシップ"
    _yahoo_divisions_cache = mapping
    return mapping


def _resolve_england_division_from_yahoo(club_ja: str) -> str | None:
    divisions = _load_yahoo_divisions()
    if not divisions:
        return None
    ja = YAHOO_CLUB_JA_ALIASES.get(club_ja, club_ja)
    norm = _normalize_club_ja(ja)
    if norm in divisions:
        return divisions[norm]
    # 表記ゆれ("リーズ"⇔"リーズ・ユナイテッド"等)を前方一致/後方一致で吸収する。
    for yahoo_norm, division in divisions.items():
        if len(yahoo_norm) < 3:
            continue
        if norm.startswith(yahoo_norm) or norm.endswith(yahoo_norm):
            return division
    return None


def main() -> None:
    if not PLAYERS_PATH.exists():
        print(f"{PLAYERS_PATH} が見つかりません。先に scrape_jp_clubs.py を実行してください。", file=sys.stderr)
        sys.exit(1)

    scraped = json.loads(PLAYERS_PATH.read_text(encoding="utf-8"))
    club_name_map: dict[str, str] = dict(scraped["club_name_map"])
    players_by_club_ja: dict[str, list[dict]] = {}
    for p in scraped["players"]:
        players_by_club_ja.setdefault(p["club_name_ja"], []).append({"name": p["name_ja"], "position": None})

    for m in _load_json(MANUAL_PLAYERS_PATH, []):
        club_name_map.setdefault(m["club_name_ja"], m["club_name_en"])
        existing = players_by_club_ja.setdefault(m["club_name_ja"], [])
        if not any(p["name"] == m["name_ja"] for p in existing):
            existing.append({"name": m["name_ja"], "position": None})

    # ゲキサカ「海外組ガイド」との突合。soccer-king側に無い選手・クラブを
    # 補完する(中黒・表記ゆれは正規化して既存クラブに寄せ、それでも
    # 一致しない場合はGEKISAKA_CLUB_EN_OVERRIDESで解決する)。
    norm_to_club_ja = {_normalize_club_ja(k): k for k in club_name_map}
    for gp in _load_json(GEKISAKA_PLAYERS_PATH, {}).get("players", []):
        gk_club_ja = gp["club_name_ja"]
        target_club_ja = norm_to_club_ja.get(_normalize_club_ja(gk_club_ja))
        if target_club_ja is None and gk_club_ja in GEKISAKA_CLUB_JA_ALIASES:
            target_club_ja = norm_to_club_ja.get(
                _normalize_club_ja(GEKISAKA_CLUB_JA_ALIASES[gk_club_ja])
            )
        if target_club_ja is None:
            name_en = GEKISAKA_CLUB_EN_OVERRIDES.get(gk_club_ja)
            if name_en is None:
                print(
                    f"  注意: ゲキサカのクラブ「{gk_club_ja}」がsoccer-king側・"
                    f"GEKISAKA_CLUB_EN_OVERRIDESのどちらにも一致しません "
                    f"({gp['name_ja']})。resolve_jp_clubs.pyにオーバーライドを追加してください。",
                    file=sys.stderr,
                )
                continue
            target_club_ja = gk_club_ja
            club_name_map.setdefault(target_club_ja, name_en)
            norm_to_club_ja[_normalize_club_ja(target_club_ja)] = target_club_ja
        existing = players_by_club_ja.setdefault(target_club_ja, [])
        if not any(p["name"] == gp["name_ja"] for p in existing):
            existing.append({"name": gp["name_ja"], "position": None})
            print(f"  ゲキサカから補完: {gp['name_ja']} ({target_club_ja})")

    cache: dict[str, dict] = _load_json(CACHE_PATH, {})

    # soccer-king側の英語名が変わるとキャッシュに当たらなくなるため、前回の
    # jp_clubs.jsonから日本語名で引き継ぐ(team_idを変えるとページURLが変わる)。
    previous = {
        _normalize_club_ja(c["team_name_ja"]): c
        for c in _load_json(OUTPUT_PATH, {}).get("clubs", [])
    }
    for club_ja, name_en in club_name_map.items():
        old = previous.get(_normalize_club_ja(club_ja))
        if old and (name_en not in cache or cache[name_en].get("unresolved")):
            cache[name_en] = {k: v for k, v in old.items() if k not in ("team_name_ja", "players")}
            _save_cache(cache)

    pending = [
        (club_ja, name_en)
        for club_ja, name_en in club_name_map.items()
        if (name_en not in cache or cache[name_en].get("unresolved")) and players_by_club_ja.get(club_ja)
    ]
    found = _search_goal([club_ja for club_ja, _ in pending]) if pending else {}
    for club_ja, name_en in pending:
        info = found.get(club_ja)
        if info is None:
            print(f"  未解決: {club_ja} ({name_en}) - 次回の実行で再び探します")
            continue
        if info["country_ja"] == "イングランド":
            info["league_name"] = _resolve_england_division_from_yahoo(club_ja) or info["league_name"]
        # team_nameはサイト表示に使うため日本語名を入れる
        cache[name_en] = {"team_id": _new_team_id(name_en), "team_name": club_ja, **info}
        print(f"  解決: {club_ja} ({info['country_ja']}/{info['league_name']})")
        _save_cache(cache)

    clubs = []
    for club_ja, name_en in club_name_map.items():
        resolved = cache.get(name_en)
        if not resolved or resolved.get("unresolved"):
            continue
        if not players_by_club_ja.get(club_ja):
            # サッカーキング側で「在籍クラブ」一覧には載っているが、
            # 選手一覧側には対応する選手が見つからないクラブ(サイト側の
            # 掲載タイミングのずれと思われる)。選手がいないと表示価値が
            # ないため出力から除く。
            print(f"  除外: {club_ja} ({name_en}) - 選手一覧に対応する選手が見つかりません")
            continue
        clubs.append(
            {
                "team_id": resolved["team_id"],
                "team_name": resolved["team_name"],
                "team_name_ja": club_ja,
                "logo": resolved["logo"],
                "league_name": resolved["league_name"],
                "country_code": resolved["country_code"],
                "country_ja": resolved["country_ja"],
                "players": players_by_club_ja.get(club_ja, []),
            }
        )
    clubs.sort(key=lambda c: c["team_name"])

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps({"clubs": clubs}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"完了: {len(clubs)}クラブを {OUTPUT_PATH} に出力しました。")


if __name__ == "__main__":
    main()
