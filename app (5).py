"""NBA stats dashboard. Data: ESPN's public (unofficial) JSON API, no key needed."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import re
import unicodedata

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

SITE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
WEB = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba"
# ESPN names a season by the year it ends: 2026-27 is 2027
SEASON = date.today().year + (1 if date.today().month >= 10 else 0)
ORANGE, GREEN, RED = "#F28C28", "#3CCB8E", "#F0616D"

st.set_page_config(page_title="Courtside NBA stats", page_icon="🏀", layout="wide")
st.markdown("""<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600;700&display=swap');
h1,h2,h3,[data-testid="stMetricValue"]{font-family:'Barlow Condensed',sans-serif!important}
[data-testid="stMetric"]{background:#16263D;border-bottom:3px solid #F28C28;border-radius:6px;padding:8px 12px}
.block-container{padding-top:3.5rem;max-width:1000px}
</style>""", unsafe_allow_html=True)


@st.cache_data(ttl=600, show_spinner=False)
def get(url, **params):
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def teams():
    data = get(f"{SITE}/teams")
    out = {}
    for item in data["sports"][0]["leagues"][0]["teams"]:
        t = item["team"]
        logos = t.get("logos") or [{}]
        out[t["displayName"]] = {"id": t["id"], "logo": logos[0].get("href"), "abbr": t.get("abbreviation", "")}
    return out


@st.cache_data(ttl=3600, show_spinner="Loading all rosters…")
def players():
    def roster(entry):
        name, team = entry
        try:
            athletes = get(f"{SITE}/teams/{team['id']}/roster").get("athletes", [])
        except requests.RequestException:
            return []
        return [{"id": a["id"], "name": a["displayName"], "team": name,
                 "logo": team["logo"],
                 "pos": a.get("position", {}).get("displayName", "N/A"),
                 "photo": a.get("headshot", {}).get("href")} for a in athletes]

    with ThreadPoolExecutor(8) as pool:
        found = [p for group in pool.map(roster, teams().items()) for p in group]
    if not found:
        raise ValueError("No rosters returned")  # errors are not cached
    return sorted(found, key=lambda p: p["name"])


def split(text):
    """'5-10' -> (5, 10)"""
    made, tried = str(text).split("-")
    return float(made), float(tried)


def game_log(player_id):
    rows = []
    for season in (SEASON, SEASON - 1):  # last season fills gaps early in the year
        try:
            data = get(f"{WEB}/athletes/{player_id}/gamelog", season=season)
        except requests.HTTPError:
            continue
        labels, events = data.get("labels", []), data.get("events", {})
        for part in data.get("seasonTypes", []):
            if "preseason" in part.get("displayName", "").lower():
                continue
            for category in part.get("categories", []):
                for game in category.get("events", []):
                    info = events.get(game.get("eventId"))
                    stats = dict(zip(labels, game.get("stats", [])))
                    if not info or "PTS" not in stats:
                        continue
                    try:
                        row = {"Date": pd.to_datetime(info["gameDate"]),
                               "Opponent": f"{info.get('atVs', '')} {info.get('opponent', {}).get('abbreviation', '')}",
                               "Result": f"{info.get('gameResult', '')} {info.get('score', '')}"}
                        for key in ("MIN", "PTS", "REB", "AST", "STL", "BLK"):
                            row[key] = float(stats[key])
                        for key in ("FG", "3PT", "FT"):
                            row[f"{key}M"], row[f"{key}A"] = split(stats[key])
                    except (KeyError, ValueError):
                        continue
                    rows.append(row)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).drop_duplicates("Date").sort_values("Date", ascending=False)


def pct(df, key):
    tried = df[f"{key}A"].sum()
    return f"{100 * df[f'{key}M'].sum() / tried:.1f}%" if tried else "N/A"


def tiles(items):
    cols = st.columns(3)
    for i, (label, value) in enumerate(items):
        cols[i % 3].metric(label, value)


def chart(x, y, title, colors=ORANGE):
    fig = go.Figure(go.Bar(x=x, y=y, marker_color=colors))
    fig.add_hline(y=sum(y) / len(y), line_dash="dash", line_color="#EAF0F7")
    fig.update_layout(title=title, template="plotly_dark", height=300,
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      margin=dict(l=10, r=10, t=40, b=10))
    fig.update_xaxes(type="category", fixedrange=True)
    fig.update_yaxes(fixedrange=True)
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})


ODDS = "https://api.the-odds-api.com/v4/sports/basketball_nba"
STATS = {"PTS": ["PTS"], "REB": ["REB"], "AST": ["AST"], "3PM": ["3PTM"],
         "PRA": ["PTS", "REB", "AST"], "PR": ["PTS", "REB"], "PA": ["PTS", "AST"], "RA": ["REB", "AST"]}
MARKETS = {"PTS": "player_points", "REB": "player_rebounds", "AST": "player_assists",
           "3PM": "player_threes", "PRA": "player_points_rebounds_assists",
           "PR": "player_points_rebounds", "PA": "player_points_assists",
           "RA": "player_rebounds_assists"}
ALIASES = {"pts": "PTS", "points": "PTS", "reb": "REB", "rebounds": "REB", "ast": "AST",
           "assists": "AST", "3pm": "3PM", "3ptm": "3PM", "3pt": "3PM", "threes": "3PM",
           "pra": "PRA", "pr": "PR", "pa": "PA", "ra": "RA"}


@st.cache_data(ttl=1800, show_spinner="Loading odds…")
def odds_get(path, key, **params):
    r = requests.get(ODDS + path, params={"apiKey": key, **params}, timeout=15)
    if not r.ok:  # never show the URL, it contains the key
        raise ValueError(f"The Odds API error {r.status_code} (401: bad key or no credits, 429: too many requests)")
    return r.json()


def clean(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = text.replace(".", "").replace("'", "").split()
    return " ".join(w for w in words if w not in ("jr", "sr", "ii", "iii", "iv"))


def fetch_lines(player, market, key):
    """Over odds for the player's next game: {line: (best price, bookmaker)}"""
    nickname = player["team"].split()[-1]
    now = pd.Timestamp.now(tz="UTC")
    games = [e for e in odds_get("/events", key)
             if pd.to_datetime(e["commence_time"]) > now
             and any(e[side].endswith(nickname) for side in ("home_team", "away_team"))]
    if not games:
        return None, {}
    game = min(games, key=lambda e: e["commence_time"])
    data = odds_get(f"/events/{game['id']}/odds", key, regions="us",
                    markets=f"{market},{market}_alternate", oddsFormat="decimal")
    lines = {}
    for book in data.get("bookmakers", []):
        for m in book.get("markets", []):
            for o in m.get("outcomes", []):
                if o.get("name") == "Over" and clean(o.get("description", "")) == clean(player["name"]):
                    if o["price"] > lines.get(o["point"], (0, ""))[0]:
                        lines[o["point"]] = (o["price"], book["title"])
    return game, lines


def parse_query(text, everyone):
    """'Desmond Bane +3PTM 2.5' -> (matching players, stat, line)"""
    stat, line, name = None, None, []
    for token in text.replace("+", " ").split():
        low = token.lower()
        if low in ALIASES:
            stat = ALIASES[low]
        elif re.fullmatch(r"\d+(\.\d+)?", low):
            line = float(low)
        else:
            name.append(low)
    wanted = clean(" ".join(name))
    found = [p for p in everyone if wanted in clean(p["name"])] if wanted else everyone
    return (found or everyone), stat, line


def next_game(team):
    abbr = teams()[team]["abbr"]
    for add in range(3):
        for e in scoreboard(et_today() + timedelta(days=add)):
            if e["status"]["type"].get("state") == "post":
                continue
            sides = {c["homeAway"]: c["team"]["abbreviation"] for c in e["competitions"][0]["competitors"]}
            if abbr in sides.values():
                home = sides["home"] == abbr
                other = sides["away" if home else "home"]
                try:
                    when = pd.to_datetime(e["date"]).tz_convert(ZoneInfo("Europe/Warsaw"))
                except Exception:
                    when = pd.to_datetime(e["date"]) + pd.Timedelta(hours=1)
                return {"abbr": other, "label": f"{'vs' if home else '@'} {other}", "when": when}
    return None


def et_today():
    try:
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


def odds_section(player, values, stat):
    market = MARKETS[stat]
    try:
        key = st.secrets.get("ODDS_API_KEY", "")
    except FileNotFoundError:
        key = ""
    if not key:
        st.caption("Add ODDS_API_KEY in Streamlit secrets to see bookmaker odds.")
        return
    if not st.toggle("Show bookmaker odds (up to 2 credits)", key=f"odds-{player['id']}-{market}"):
        return
    try:
        game, lines = fetch_lines(player, market, key)
    except requests.RequestException:
        st.error("Couldn't reach The Odds API. Try again later.")
        return
    except ValueError as error:
        st.error(str(error))
        return
    if game is None:
        st.warning("No upcoming game with odds for this team.")
    elif not lines:
        st.warning("No odds for this player and stat yet. Try closer to the game.")
    else:
        st.caption(f"{game['away_team']} at {game['home_team']}. Odds are cached 30 min and may have changed.")
        rows = [{"Line": f"{int(p) + 1}+", "Best odds": f"{lines[p][0]:.2f}", "Bookmaker": lines[p][1],
                 f"Hit (last {len(values)})": f"{int((values > p).sum())}/{len(values)}"} for p in sorted(lines)]
        st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)


def coverage_section(player, log, df, stat_q, line_q):
    labels = list(STATS)
    stat = st.radio("Stat", labels, index=labels.index(stat_q) if stat_q in labels else 0, horizontal=True)
    full = log.assign(Value=log[STATS[stat]].sum(axis=1))
    default = line_q if line_q is not None else round(full.Value.head(10).mean() * 2) / 2
    line = st.number_input(f"Line ({stat}), counts as Over when higher", value=float(default), step=0.5)
    cols = st.columns(4)
    for col, n in zip(cols, (5, 10, 15, 20)):
        part = full.head(n)
        hits = int((part.Value > line).sum())
        col.metric(f"Last {len(part)} ({hits}/{len(part)})", f"{hits / len(part):.0%}")
    sub = full.head(len(df)).iloc[::-1]
    fig = go.Figure(go.Bar(
        x=list(range(len(sub))), y=sub.Value, text=sub.Value.map(lambda v: f"{v:g}"),
        textposition="inside", marker_color=[GREEN if v > line else RED for v in sub.Value]))
    fig.add_hline(y=line, line_dash="dash", line_color="#9FB0C6")
    fig.update_layout(template="plotly_dark", height=320, paper_bgcolor="rgba(0,0,0,0)",
                      plot_bgcolor="rgba(0,0,0,0)", margin=dict(l=10, r=10, t=20, b=10),
                      title=f"{stat} in last {len(sub)} games, line {line:g}")
    fig.update_xaxes(tickvals=list(range(len(sub))), fixedrange=True,
                     ticktext=[o.replace("vs ", "").replace("@ ", "@") for o in sub.Opponent])
    fig.update_yaxes(fixedrange=True)
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
    odds_section(player, full.head(len(df)).Value, stat)

    st.subheader("Head to head")
    nxt = next_game(player["team"])
    if not nxt:
        st.info("No upcoming game found in the next 3 days.")
        return
    st.caption(f"Next game: {nxt['label']}, {nxt['when']:%a %d %b %H:%M} Polish time. Games vs this team in the last two seasons.")
    h2h = full[full.Opponent.str.endswith(nxt["abbr"])]
    if h2h.empty:
        st.info(f"No games vs {nxt['abbr']} found.")
        return
    hits = int((h2h.Value > line).sum())
    tiles([("Games", str(len(h2h))), (f"Avg {stat}", f"{h2h.Value.mean():.1f}"),
           (f"Over {line:g}", f"{hits}/{len(h2h)}")])
    table = h2h[["Date", "Opponent", "Result", "Value"]].rename(columns={"Value": stat}).copy()
    table["Date"] = table.Date.dt.strftime("%d %b %Y")
    st.dataframe(table, hide_index=True, use_container_width=True)


@st.cache_data(ttl=60, show_spinner=False)
def scoreboard(day):
    return get_fresh(f"{SITE}/scoreboard", dates=day.strftime("%Y%m%d")).get("events", [])


def get_fresh(url, **params):
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def schedule_page():
    try:
        local = ZoneInfo("Europe/Warsaw")
    except Exception:
        local = timezone(timedelta(hours=1))
    # NBA game days follow US Eastern time, so "Today" means the US game day
    try:
        today = datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        today = (datetime.now(timezone.utc) - timedelta(hours=5)).date()
    pick = st.radio("Day", ["Yesterday", "Today", "Tomorrow", "Other date"], index=1, horizontal=True)
    offset = {"Yesterday": -1, "Today": 0, "Tomorrow": 1}
    day = today + timedelta(days=offset[pick]) if pick in offset else st.date_input("Date", today)
    st.caption(f"Game day {day:%a %d %b %Y} (US date). Times are Polish time.")
    events = scoreboard(day)
    if not events:
        st.info("No games on this day.")
        return
    for event in sorted(events, key=lambda e: e["date"]):
        comp = event["competitions"][0]
        status = event["status"]["type"]
        sides = {c["homeAway"]: c for c in comp["competitors"]}
        start = pd.to_datetime(event["date"]).to_pydatetime().astimezone(local)
        state = status.get("state")
        right = f"{start:%H:%M}" if state == "pre" else status.get("shortDetail", "")
        cells = []
        for side in ("away", "home"):
            c = sides[side]
            team = c["team"]
            score = c.get("score", "") if state != "pre" else ""
            weight = 700 if c.get("winner") else 400
            cells.append(
                f"<div style='display:flex;align-items:center;gap:10px;margin:2px 0'>"
                f"<img src='{team.get('logo', '')}' width='28'>"
                f"<span style='flex:1;font-weight:{weight}'>{team.get('displayName', '')}</span>"
                f"<span style='font-size:1.2rem;font-weight:{weight}'>{score}</span></div>")
        accent = GREEN if state == "in" else ORANGE
        st.markdown(
            f"<div style='background:#16263D;border-left:4px solid {accent};border-radius:6px;"
            f"padding:10px 14px;margin-bottom:10px'>{''.join(cells)}"
            f"<div style='color:#9FB0C6;font-size:.85rem;margin-top:4px'>{right}</div></div>",
            unsafe_allow_html=True)


def player_page():
    everyone = players()
    query = st.text_input("Quick search", placeholder="e.g. Desmond Bane 3PM 2.5")
    options, stat_q, line_q = parse_query(query, everyone)
    choice = st.selectbox(
        "Pick a player", options, index=0 if query and len(options) == 1 else None, placeholder="Type a name",
        format_func=lambda p: f"{p['name']} ({p['team']})")
    if not choice:
        st.info("Pick a player to see recent form. Only players on a current roster are listed.")
        return
    left, right = st.columns([1, 2])
    if choice["photo"]:
        left.image(choice["photo"])
    else:
        left.write("No photo available")
    right.subheader(choice["name"])
    right.write(f"{choice['team']}, {choice['pos']}")
    if choice["logo"]:
        right.image(choice["logo"], width=60)

    log = game_log(choice["id"])
    if log.empty:
        st.warning("No game data for this player in the last two seasons.")
        return
    count = st.radio("Games", [5, 10, 15, 20], horizontal=True)
    df = log.head(count)
    st.caption(f"Averages over {len(df)} games, {df.Date.min():%d %b %Y} to {df.Date.max():%d %b %Y}")
    avg = lambda k: f"{df[k].mean():.1f}"
    tiles([("PPG", avg("PTS")), ("RPG", avg("REB")), ("APG", avg("AST")),
           ("FG%", pct(df, "FG")), ("3P%", pct(df, "3PT")), ("FT%", pct(df, "FT")),
           ("Steals", avg("STL")), ("Blocks", avg("BLK")), ("Minutes", avg("MIN"))])

    coverage_section(choice, log, df, stat_q, line_q)

    table = df.copy()
    table["Date"] = table.Date.dt.strftime("%d %b %Y")
    for key in ("FG", "3PT", "FT"):
        table[key] = [f"{int(m)}-{int(a)}" for m, a in zip(df[f"{key}M"], df[f"{key}A"])]
    st.dataframe(table[["Date", "Opponent", "Result", "MIN", "PTS", "REB", "AST",
                        "STL", "BLK", "FG", "3PT", "FT"]], hide_index=True, use_container_width=True)


def results(team_id):
    games = {}
    for season in (SEASON, SEASON - 1):
        for season_type in (2, 3):  # regular season, playoffs
            try:
                data = get(f"{SITE}/teams/{team_id}/schedule", season=season, seasontype=season_type)
            except requests.HTTPError:
                continue
            for event in data.get("events", []):
                comp = event["competitions"][0]
                if not comp.get("status", {}).get("type", {}).get("completed"):
                    continue
                sides = comp["competitors"]
                us = next(s for s in sides if str(s["team"]["id"]) == str(team_id))
                them = next(s for s in sides if s is not us)
                try:
                    scored, allowed = (int(float(s["score"]["value"])) for s in (us, them))
                except (KeyError, TypeError, ValueError):
                    continue
                games[event["id"]] = {
                    "id": event["id"], "Date": pd.to_datetime(event["date"]),
                    "Opponent": ("vs " if us["homeAway"] == "home" else "@ ") + them["team"]["abbreviation"],
                    "Result": "W" if scored > allowed else "L",
                    "Scored": scored, "Allowed": allowed}
    return sorted(games.values(), key=lambda g: g["Date"], reverse=True)[:15]


def box(game_id, team_id):
    wanted = {"fieldGoalPct": "FG%", "threePointFieldGoalPct": "3P%", "freeThrowPct": "FT%",
              "totalRebounds": "REB", "assists": "AST", "steals": "STL",
              "blocks": "BLK", "turnovers": "TO"}
    try:
        data = get(f"{SITE}/summary", event=game_id)
        for side in data["boxscore"]["teams"]:
            if str(side["team"]["id"]) == str(team_id):
                return {wanted[s["name"]]: pd.to_numeric(s["displayValue"], errors="coerce")
                        for s in side["statistics"] if s["name"] in wanted}
    except (requests.RequestException, KeyError, ValueError):
        pass
    return {}


def team_page():
    all_teams = teams()
    names = sorted(all_teams)
    start = names.index("Chicago Bulls") if "Chicago Bulls" in names else 0
    name = st.selectbox("Search for a team", names, index=start)
    team = all_teams[name]
    if team["logo"]:
        st.image(team["logo"], width=100)
    st.subheader(name)
    with st.spinner("Loading games…"):
        games = results(team["id"])
        if not games:
            st.warning("No finished games found.")
            return
        count = st.radio("Games", [5, 10, 15], horizontal=True)
        with ThreadPoolExecutor(5) as pool:
            boxes = list(pool.map(lambda g: box(g["id"], team["id"]), games[:count]))
    df = pd.DataFrame([{**g, **b} for g, b in zip(games[:count], boxes)])
    wins = int((df.Result == "W").sum())
    st.caption(f"Last {len(df)} games. Shooting percentages are averages of each game's percentage.")
    extra = [c for c in ("FG%", "3P%", "FT%", "REB", "AST", "STL", "BLK", "TO") if c in df]
    tiles([("Record", f"{wins}-{len(df) - wins}"), ("Points", f"{df.Scored.mean():.1f}"),
           ("Allowed", f"{df.Allowed.mean():.1f}")] +
          [(c, f"{df[c].mean():.1f}") for c in extra if df[c].notna().any()])
    old_first = df.iloc[::-1]
    margin = old_first.Scored - old_first.Allowed
    chart(old_first.Date.dt.strftime("%d %b") + " " + old_first.Opponent, margin,
          "Point margin (green = win)", [GREEN if m > 0 else RED for m in margin])
    df["Date"] = df.Date.dt.strftime("%d %b %Y")
    st.dataframe(df.drop(columns="id"), hide_index=True, use_container_width=True)


st.title("🏀 Courtside")
page = st.radio("Section", ["Players", "Teams", "Schedule"], horizontal=True, label_visibility="collapsed")
if st.button("Refresh data"):
    st.cache_data.clear()
try:
    {"Players": player_page, "Teams": team_page, "Schedule": schedule_page}[page]()
except (requests.RequestException, ValueError, KeyError, IndexError, StopIteration) as error:
    st.error("Couldn't load data from ESPN. Wait a minute, then tap Refresh data.")
    st.caption(f"Details: {type(error).__name__}: {error}")
st.caption("Data and images: ESPN public endpoints (unofficial).")
