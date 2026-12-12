import re
import datetime as dt
import requests
import pandas as pd
import streamlit as st

BASE = "https://offline.turfinfo.api.pmu.fr/rest/client/7/programme"
HEADERS = {"User-Agent": "Mozilla/5.0"}

# மதிப்பெண் weights (back-test செய்து மாற்றலாம்)
W_ODDS, W_FORM, W_CAREER, W_CLEAN = 45.0, 30.0, 15.0, 10.0
BAD = 99  # 0 (10+ இடம்), D, A, T, R, N = மோசமான முடிவு


# ---------------- API ----------------
def get_json(url):
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


@st.cache_data(ttl=300)
def get_programme(date_str):
    return get_json(f"{BASE}/{date_str}")


@st.cache_data(ttl=300)
def get_participants(date_str, r, c):
    data = get_json(f"{BASE}/{date_str}/R{r}/C{c}/participants")
    return data.get("participants", [])


@st.cache_data(ttl=3600)
def get_place_payouts(date_str, r, c):
    """Simple Placé இறுதிப் பணம்: {குதிரை எண்: 1€-க்குத் திரும்பும் தொகை}"""
    try:
        data = get_json(f"{BASE}/{date_str}/R{r}/C{c}/rapports-definitifs")
    except Exception:
        return {}
    for pari in data:
        if pari.get("typePari") == "SIMPLE_PLACE":
            out = {}
            for rp in pari.get("rapports", []):
                try:
                    out[int(rp["combinaison"])] = rp["dividendePourUnEuro"] / 100.0
                except Exception:
                    pass
            return out
    return {}


# ---------------- திருத்தம் 1: musique ----------------
def parse_music(music):
    """'1a2a(24)Da3a' -> [1, 2, 99, 3]. ஆண்டு (24) நீக்கப்படும்."""
    s = re.sub(r"\(\d+\)", "", music or "")
    out = []
    for place, _disc in re.findall(r"([0-9DATRN])([a-z])", s):
        if place.isdigit() and place != "0":
            out.append(int(place))
        else:
            out.append(BAD)
    return out


# ---------------- திருத்தம் 2: odds (back-test-இல் எதிர்காலத் தரவு இல்லை) ----------------
def get_odds(p, live=True):
    keys = ("dernierRapportDirect", "dernierRapportReference") if live \
        else ("dernierRapportReference",)
    for key in keys:
        v = (p.get(key) or {}).get("rapport")
        if v and v > 0:
            return float(v)
    return None


# ---------------- திருத்தம் 3: place விதி ----------------
def paid_places(n_runners):
    """PMU Simple Placé: 8+ குதிரைகள் -> 3 இடம், 4-7 -> 2 இடம், <4 -> இல்லை."""
    if n_runners >= 8:
        return 3
    if n_runners >= 4:
        return 2
    return 0


def is_runner(p):
    return (p.get("statut") or "PARTANT") == "PARTANT"


# ---------------- திருத்தம் 4: மதிப்பெண் ----------------
def safety_scores(runners, live=True):
    """ஒவ்வொரு குதிரைக்கும் 0-100 மதிப்பெண். Odds போட்டிக்குள் normalize செய்யப்படுகிறது."""
    inv = {}
    for p in runners:
        o = get_odds(p, live)
        if o:
            inv[p.get("numPmu")] = 1.0 / o
    total = sum(inv.values())
    prob = {k: v / total for k, v in inv.items()} if total else {}
    best = max(prob.values()) if prob else 1.0

    scores = {}
    for p in runners:
        num = p.get("numPmu")
        score = 0.0

        # 1. சந்தை: போட்டிக்குள் உள்ள வாய்ப்பு (அதிகபட்சம் 45)
        if num in prob:
            score += W_ODDS * prob[num] / best

        # 2. சமீபத்திய form: கடைசி 6 ஓட்டம், புதியதுக்கு அதிக எடை (அதிகபட்சம் 30)
        places = parse_music(p.get("musique"))[:6]
        if places:
            weights = [6, 5, 4, 3, 2, 1][: len(places)]
            got = sum(w for w, x in zip(weights, places) if 1 <= x <= 3)
            score += W_FORM * got / sum(weights)

        # 3. Career top-3 விகிதம் (அதிகபட்சம் 15)
        #    nombrePlaces-இல் 4-5 இடங்களும் சேரும், அதனால் 1+2+3 மட்டும் எடுக்கிறோம்
        runs = p.get("nombreCourses") or 0
        if runs >= 3:
            top3 = ((p.get("nombreVictoires") or 0)
                    + (p.get("nombrePlacesSecond") or 0)
                    + (p.get("nombrePlacesTroisieme") or 0))
            score += W_CAREER * min(1.0, top3 / runs)

        # 4. கடைசி 6 ஓட்டத்தில் D/A/T/0 இல்லை (அதிகபட்சம் 10)
        if places and BAD not in places:
            score += W_CLEAN

        scores[num] = round(score, 1)
    return scores


def rank_race(date_str, r, c, live=True):
    runners = [p for p in get_participants(date_str, r, c) if is_runner(p)]
    scores = safety_scores(runners, live)
    rows = []
    for p in runners:
        rows.append({
            "Number": p.get("numPmu"),
            "Horse": p.get("nom"),
            "Jockey/Driver": p.get("driver") or p.get("jockey"),
            "Form": p.get("musique"),
            "Odds": get_odds(p, live),
            "Safety": scores.get(p.get("numPmu"), 0.0),
        })
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values("Safety", ascending=False).reset_index(drop=True)
    return df


def results_from_course(course):
    """போட்டியின் வருகை வரிசை (dead heat-உம் சரியாகக் கையாளப்படும்)."""
    arr = course.get("ordreArrivee") or []
    return arr


def paid_finishers(arrivee, n_paid):
    out = []
    for group in arrivee[:n_paid]:
        out.extend(group if isinstance(group, list) else [group])
    return out


# ---------------- திருத்தம் 5: போட்டி வடிகட்டிகள் ----------------
def is_quinte(course):
    return any("QUINTE" in (p.get("typePari") or "") for p in course.get("paris", []))


def confidence_label(df, min_top=60, min_gap=8):
    if len(df) < 2:
        return "n/a"
    gap = df.iloc[0]["Safety"] - df.iloc[1]["Safety"]
    top = df.iloc[0]["Safety"]
    if top >= min_top and gap >= min_gap:
        return "STRONG anchor"
    if top >= min_top - 10:
        return "OK anchor"
    return "WEAK - skip this race"


def race_filter(course, n_runners, max_runners, skip_quinte):
    if paid_places(n_runners) == 0:
        return "4-க்குக் குறைவான குதிரைகள் - place பணம் இல்லை"
    if n_runners > max_runners:
        return f"{n_runners} குதிரைகள் - மிக அதிகம்"
    if skip_quinte and is_quinte(course):
        return "Quinté போட்டி"
    return None


# ---------------- UI ----------------
st.set_page_config(page_title="PMU Anchor Helper", layout="wide")
st.title("PMU Anchor Helper")
st.caption("Anchor = போட்டியில் மிகப் பாதுகாப்பான குதிரை. உறுதி அல்ல.")

with st.sidebar:
    st.header("அமைப்புகள்")
    min_top = st.slider("STRONG-க்குக் குறைந்தபட்ச மதிப்பெண்", 40, 80, 60)
    min_gap = st.slider("1-க்கும் 2-க்கும் இடையிலான குறைந்தபட்ச இடைவெளி", 0, 25, 8)
    max_runners = st.slider("அதிகபட்சக் குதிரைகள்", 6, 20, 14)
    skip_quinte = st.checkbox("Quinté போட்டிகளைத் தவிர்க்க", value=True)

tab1, tab2 = st.tabs(["போட்டி தேர்வு", "Back-test"])

with tab1:
    day = st.date_input("தேதி", dt.date.today())
    date_str = day.strftime("%d%m%Y")

    try:
        prog = get_programme(date_str)
        reunions = prog["programme"]["reunions"]
    except Exception as e:
        st.error(f"Programme-ஐ ஏற்ற முடியவில்லை: {e}")
        st.stop()

    labels = {}
    for ru in reunions:
        num = ru["numOfficiel"]
        hip = ru.get("hippodrome", {}).get("libelleCourt", "")
        labels[f"R{num} - {hip}"] = ru

    choice = st.selectbox("கூட்டம் (R)", list(labels.keys()))
    reunion = labels[choice]
    r_num = reunion["numOfficiel"]

    c_labels = {}
    for co in reunion.get("courses", []):
        name = (f"C{co['numOrdre']} - {co.get('libelle', '')} "
                f"({co.get('discipline', '')}, {co.get('nombreDeclaresPartants', '?')} குதிரைகள்)")
        c_labels[name] = co

    c_choice = st.selectbox("போட்டி (C)", list(c_labels.keys()))
    course = c_labels[c_choice]
    c_num = course["numOrdre"]

    df = rank_race(date_str, r_num, c_num, live=True)
    if df.empty:
        st.warning("குதிரைகள் கிடைக்கவில்லை.")
    else:
        n = len(df)
        n_paid = paid_places(n)
        reason = race_filter(course, n, max_runners, skip_quinte)
        label = confidence_label(df, min_top, min_gap)
        anchor = df.iloc[0]

        if reason:
            st.error(f"இந்தப் போட்டியைத் தவிருங்கள்: {reason}")
        elif label.startswith("WEAK"):
            st.error("WEAK - இந்தப் போட்டியைத் தவிருங்கள்")
        else:
            st.success(f"ANCHOR: number {anchor['Number']} - {anchor['Horse']}")

        st.write(f"பாதுகாப்பு மதிப்பெண் {anchor['Safety']} / 100 - {label}")
        st.write(f"{n} குதிரைகள் ஓடுகின்றன - Simple Placé முதல் {n_paid} இடங்களுக்குப் பணம் தரும்.")

        st.subheader("Couple Place கூட்டாளி (ஒன்றைத் தேர்ந்தெடுங்கள்)")
        st.dataframe(df.iloc[1:3], width="stretch")

        st.subheader("எல்லாக் குதிரைகளும்")
        st.dataframe(df, width="stretch")

with tab2:
    st.write("கடந்த நாட்களில் anchor place ஆனதா? Simple Placé-இல் 1€ கட்டியிருந்தால் லாபம் என்ன?")
    days_back = st.slider("எத்தனை நாள் முன்பு வரை", 3, 60, 14)
    only_strong = st.checkbox("STRONG, OK anchor-கள் மட்டும்", value=True)

    if st.button("Back-test இயக்கு"):
        rows = []
        bar = st.progress(0.0)
        for i in range(1, days_back + 1):
            d = (dt.date.today() - dt.timedelta(days=i)).strftime("%d%m%Y")
            try:
                prog = get_programme(d)
            except Exception:
                bar.progress(i / days_back)
                continue
            for ru in prog["programme"]["reunions"]:
                rn = ru["numOfficiel"]
                for co in ru.get("courses", []):
                    cn = co["numOrdre"]
                    arrivee = results_from_course(co)
                    if not arrivee:
                        continue
                    try:
                        df = rank_race(d, rn, cn, live=False)
                    except Exception:
                        continue
                    if df.empty or df["Odds"].isna().all():
                        continue
                    n = len(df)
                    if race_filter(co, n, max_runners, skip_quinte):
                        continue
                    label = confidence_label(df, min_top, min_gap)
                    if only_strong and label.startswith("WEAK"):
                        continue
                    anchor = int(df.iloc[0]["Number"])
                    placed = anchor in paid_finishers(arrivee, paid_places(n))
                    payout = get_place_payouts(d, rn, cn).get(anchor, 0.0) if placed else 0.0
                    rows.append({
                        "Date": d, "Race": f"R{rn}C{cn}",
                        "Discipline": co.get("discipline", ""),
                        "Runners": n, "Anchor": anchor,
                        "Score": df.iloc[0]["Safety"], "Label": label,
                        "Placed": placed, "Return": payout,
                    })
            bar.progress(i / days_back)