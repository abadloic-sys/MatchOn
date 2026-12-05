"""MatchOn: serveur de test, aucune cle privee dans le depot."""
import os, json, re, time, threading, datetime as dt, html, unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.parse import urlencode, quote, urlsplit, parse_qs
import hashlib, hmac, secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
PARIS = ZoneInfo("Europe/Paris")
UTC = dt.timezone.utc
SPORTS = ["Football","Basketball","Rugby","Tennis","Hockey","Football américain","Formule 1","MotoGP","Cyclisme","MMA","Handball","Golf","Volley-ball","Baseball","Sports d’hiver","Athlétisme"]
MAP = {"Soccer":"Football","Basketball":"Basketball","Ice Hockey":"Hockey","American Football":"Football américain","Rugby":"Rugby","Rugby Union":"Rugby","Rugby League":"Rugby","Tennis":"Tennis","Cycling":"Cyclisme","Handball":"Handball","Golf":"Golf","Volleyball":"Volley-ball","Baseball":"Baseball","Athletics":"Athlétisme","Skiing":"Sports d’hiver"}
TEST_SPORTS = ["Soccer","Basketball","Ice Hockey","Rugby","Tennis","Handball","American Football","Motorsport","Cycling","Fighting"]
HORIZON = 14
HISTORY = 7
DURATIONS = {"Football":120,"Basketball":150,"Hockey":160,"Rugby":115,"Handball":105,"Tennis":180,"Formule 1":150,"MotoGP":90,"Football américain":210}
def text(s):
    return html.unescape(re.sub(r"<[^>]*>","",s)).strip()
def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKD",str(s).casefold()) if c.isalnum())
def key(e):
    # Exact time plus explicit aliases only; no fuzzy cross-sport match.
    aliases={"football":{"olympiquedemarseille":"marseille","olympiquemarseille":"marseille","parissaintgermain":"psg","parissg":"psg","olympiquelyonnais":"lyon","olympiquelyon":"lyon","losclille":"lille","lilleosc":"lille","ajauxerre":"auxerre","rclens":"lens","havreac":"lehavre","lehavreac":"lehavre","asmonaco":"monaco","angerssco":"angers","parisfc":"parisfc","lemansfc":"lemans","staderennaisfc1901":"rennes","staderennaisfc":"rennes","staderennais":"rennes","stadebrestois29":"brest","stadebrestois":"brest","ogcnice":"nice","estactroyes":"troyes","toulousefc":"toulouse","fclorient":"lorient","manchesterunitedfc":"manchesterunited","coventrycityfc":"coventry","arsenalfc":"arsenal","liverpoolfc":"liverpool","manchestercityfc":"manchestercity","astonvillafc":"astonvilla","fcbarcelona":"barcelone","barcelona":"barcelone","realmadridcf":"realmadrid"}}
    a=aliases.get(norm(e["sport"]),{})
    home,away=norm(e["home"]),norm(e["away"])
    return (e["sport"], e["start"][:16], a.get(home,home), a.get(away,away))
def seed_events():
    # Parse the preserved V7 editorial snapshot. No new schedule is invented.
    source = (ROOT / "index.html").read_text(encoding="utf-8")
    rows = []
    seen = set()
    for attrs, body in re.findall(r"<article\b([^>]*)>(.*?)</article>",source,re.S):
        if 'data-start=' not in attrs or 'class="event ' not in attrs: continue
        start = re.search(r'data-start="([^"]+)"',attrs)
        sport = re.search(r"\bs(\d+)\b",attrs)
        league = re.search(r'<div class="league">(.*?)</div>',body,re.S)
        teams = re.findall(r'<div class="team"><span class="crest">.*?</span><span>(.*?)</span></div>',body,re.S)
        channel = re.search(r'<div class="channel[^"]*">.*?<b>(.*?)</b>',body,re.S)
        if not (start and sport and league and teams and channel): continue
        n = int(sport.group(1))
        if n >= len(SPORTS): continue
        raw_league = text(league.group(1))
        league_name = raw_league.split(" ",1)[1] if " " in raw_league else raw_league
        sources = list(dict.fromkeys(html.unescape(v) for v in re.findall(r'<a class="source" href="([^"]+)"',body) if v.startswith("https://")))
        notes = re.search(r'<div class="channel[^"]*">.*?<small[^>]*>(.*?)</small>',body,re.S)
        e = dict(start=start.group(1),sport=SPORTS[n],league=league_name,home=text(teams[0]),away=text(teams[1]) if len(teams)>1 else "",channels=[text(channel.group(1))],free="free-event" in attrs,sources=sources,note=text(notes.group(1)) if notes else "Programme éditorial du 5 décembre 2026",origin="editorial")
        k=key(e)
        if k not in seen: rows.append(e); seen.add(k)
    return rows

SEED=seed_events()
LOCK=threading.Lock()
CACHE={"rows":[],"diagnostics":{"ok":0,"requests":0,"failed":0,"raw":0,"rejected":0},"day":"","attempt":0.0,"updated":None,"refreshing":False}
def score_fields(row):
    raw = norm(row.get("strStatus") or "")
    done = raw in {"ft","aet","pen","finished","matchfinished","fulltime","final","afterextratime","afterpenalties","gameover"}
    live = raw in {"live","inprogress","1h","2h","ht","halftime","et","firsthalf","secondhalf"}
    status = "finished" if done else "ongoing" if live else "postponed" if raw in {"pst","postponed"} else "cancelled" if raw in {"canc","cancelled","canceled"} else None
    def score(v):
        return int(str(v)) if v is not None and str(v).isdigit() else None
    h,a = score(row.get("intHomeScore")),score(row.get("intAwayScore"))
    return dict(provider_status=status,home_score=h if done else None,away_score=a if done else None)

def tv_row(row, fixture=False):
    if not fixture and norm(row.get("strCountry","")) not in ("france","fr"): return None
    name=str(row.get("strEvent") or "").strip()
    ch=str(row.get("strChannel") or "").strip()
    sp=str(row.get("strSport") or "")
    sport=next((v for k,v in MAP.items() if k.casefold()==sp.casefold()),None)
    if sp.casefold()=="motorsport":
        if re.search(r"formula\s*1|formule\s*1|\bf1\b",name,re.I): sport="Formule 1"
        elif "motogp" in name.casefold(): sport="MotoGP"
    if sp.casefold() in ("fighting","mixed martial arts") and re.search(r"ufc|mma",name,re.I): sport="MMA"
    ts=row.get("strTimeStamp") or row.get("strTimestamp")
    if not ts and row.get("dateEvent") and row.get("strTime"):
        ts=str(row["dateEvent"])+"T"+str(row["strTime"])
    if not(ts and sport and name and (ch or fixture)): return None
    try:
        if "T" not in str(ts) and " " not in str(ts): return None
        start=dt.datetime.fromisoformat(str(ts).replace("Z","+00:00"))
        if not start.tzinfo: start=start.replace(tzinfo=UTC)
        start=start.astimezone(PARIS)
    except (ValueError,TypeError): return None
    parts=re.split(r"\s+(?:vs\.?|v\.?|–|—)\s+",name,maxsplit=1,flags=re.I)
    return dict(start=start.isoformat(),sport=sport,league=str(row.get("strLeague") or "Compétition non renseignée"),home=str(row.get("strHomeTeam") or parts[0]),away=str(row.get("strAwayTeam") or (parts[1] if len(parts)>1 else "")),channels=[ch] if ch and not fixture else [],free=None,sources=["https://www.thesportsdb.com/"],note="Calendrier contributif · diffusion à confirmer" if fixture else "Diffuseur contributif · horaire et accès à vérifier",origin="api",provider_id=str(row.get("idEvent") or ""),**score_fields(row))

def fetch_tv(day):
    private=os.getenv("THESPORTSDB_KEY","").strip()
    trial=os.getenv("MATCHON_TRIAL","1")=="1"
    if not trial and not private: return [],dict(requests=0,ok=0,failed=0,raw=0,rejected=0,disabled=True)
    api_key=private or "123"
    offsets=list(range(-HISTORY,HORIZON))
    queries=[(day+dt.timedelta(days=i), "tv", "") for i in offsets]
    queries += [(day+dt.timedelta(days=i), "calendar", sp) for i in offsets for sp in (["Soccer","Basketball","Ice Hockey","Rugby"] if trial else TEST_SPORTS)]
    queries.sort(key=lambda q: (q[0]<day,abs((q[0]-day).days),q[1]!="tv",q[2]!="Soccer"))
    rows=[]
    diag=dict(requests=0,ok=0,failed=0,raw=0,rejected=0,trial=trial,tv_ok=0,calendar_ok=0,planned=len(queries))
    consecutive_failures=0
    for date,kind,sport in queries:
        started=time.monotonic()
        params={"d":date.isoformat()}
        if kind=="tv": params["a"]="France"
        if sport: params["s"]=sport
        endpoint="eventstv.php" if kind=="tv" else "eventsday.php"
        diag["requests"]+=1
        try:
            url="https://www.thesportsdb.com/api/v1/json/"+quote(api_key,safe="")+"/"+endpoint+"?"+urlencode(params)
            with urlopen(Request(url,headers={"Accept":"application/json","User-Agent":"MatchOn/8.0"}),timeout=7) as r:
                data=json.loads(r.read(6_000_000))
            keys=("tvevents","tv") if kind=="tv" else ("events",)
            if not isinstance(data,dict) or not any(k in data for k in keys): raise ValueError("unexpected response")
            raw=next(data[k] for k in keys if k in data) or []
            if not isinstance(raw,list): raise ValueError("unexpected rows")
            parsed=[e for x in raw if isinstance(x,dict) and (e:=tv_row(x,fixture=kind=="calendar"))]
            rows.extend(parsed)
            diag["ok"]+=1
            diag["tv_ok" if kind=="tv" else "calendar_ok"]+=1
            diag["raw"]+=len(raw)
            diag["rejected"]+=len(raw)-len(parsed)
            consecutive_failures=0
        except Exception as exc:
            diag["failed"]+=1
            diag["last_error"]=type(exc).__name__+(" "+str(exc.code) if hasattr(exc,"code") else "")
            consecutive_failures+=1
            # Stop the batch immediately on a provider rate limit.
            if getattr(exc,"code",None)==429 or consecutive_failures>=5: break
        if trial: time.sleep(max(0,2.2-(time.monotonic()-started)))
        if rows and diag["ok"]%5==0:
            with LOCK:
                CACHE["rows"]=merge_cached(CACHE["rows"],rows,day)
                CACHE["diagnostics"]=dict(diag)
                CACHE["updated"]=dt.datetime.now(PARIS).isoformat()
    return rows,diag

def merge_cached(old,new,day):
    merged={}
    for e in [*old,*new]:
        try:
            d=dt.datetime.fromisoformat(e["start"]).astimezone(PARIS).date()
        except (ValueError,TypeError,KeyError): continue
        if not day-dt.timedelta(days=HISTORY)<=d<day+dt.timedelta(days=HORIZON): continue
        k=(key(e),e.get("provider_id",""))
        if k not in merged: merged[k]=dict(e); continue
        prev=merged[k]
        combined={**prev,**e}
        combined["channels"]=list(dict.fromkeys(prev.get("channels",[])+e.get("channels",[])))
        if not e.get("provider_status") or prev.get("provider_status")=="finished" and e.get("provider_status")!="finished":
            for field in ("provider_status","home_score","away_score"): combined[field]=prev.get(field)
        merged[k]=combined
    return list(merged.values())

def football_data(day):
    token=os.getenv("FOOTBALL_DATA_TOKEN","").strip()
    if not token: return [],{"configured":False}
    # The API restricts date ranges; use two consecutive windows.
    rows=[]
    try:
        for first,last in [(-HISTORY,-1),(0,6),(7,HORIZON-1)]:
            params=urlencode({"dateFrom":(day+dt.timedelta(days=first)).isoformat(),"dateTo":(day+dt.timedelta(days=last)).isoformat()})
            req=Request("https://api.football-data.org/v4/matches?"+params,headers={"X-Auth-Token":token,"Accept":"application/json","User-Agent":"MatchOn/8.0"})
            with urlopen(req,timeout=12) as res: payload=json.loads(res.read(6_000_000))
            for m in payload["matches"]:
                start=dt.datetime.fromisoformat(m["utcDate"].replace("Z","+00:00")).astimezone(PARIS)
                h=m["homeTeam"]["name"]; a=m["awayTeam"]["name"]
                if not h or not a: continue
                status={"FINISHED":"finished","IN_PLAY":"ongoing","PAUSED":"ongoing","POSTPONED":"postponed","CANCELLED":"cancelled","SUSPENDED":"postponed"}.get(m.get("status"))
                score=m.get("score",{}).get("fullTime",{}) if status=="finished" else {}
                rows.append(dict(start=start.isoformat(),sport="Football",league=m["competition"]["name"],home=h,away=a,channels=[],free=None,sources=["https://www.football-data.org/"],note="Calendrier football-data.org · diffusion à confirmer",origin="calendar",provider_id="fd:"+str(m["id"]),provider_status=status,home_score=score.get("home"),away_score=score.get("away")))
        return rows,{"configured":True,"ok":True,"events":len(rows)}
    except Exception as exc:
        return rows,{"configured":True,"ok":False,"error":type(exc).__name__+(" "+str(exc.code) if hasattr(exc,"code") else "")}

# Open datasets: https://sporting-events.org/data/ (attribution required).
OPEN_DATASETS=[
    ("football","Football"),("ligue-1","Football"),("nba","Basketball"),
    ("nhl-ice-hockey","Hockey"),("tennis","Tennis"),
    ("rugby-union","Rugby"),("american-football","Football américain"),
    ("basketball","Basketball"),("ice-hockey","Hockey"),("golf","Golf"),
    ("cycling","Cyclisme"),("mma","MMA"),("baseball","Baseball"),
    ("winter-sports","Sports d’hiver"),("athletics","Athlétisme"),
    ("formula-1","Formule 1"),("motogp","MotoGP")
]
def open_dataset_row(row, sport, competition, slug, day):
    if not isinstance(row,dict): return None
    h=str(row.get("home_team") or "").strip()
    a=str(row.get("away_team") or "").strip()
    fixture=str(row.get("fixture") or "").strip()
    # Do not publish generic opening weekends as individual matches.
    if not h or not a:
        if sport in {"Football","Basketball","Hockey","Rugby","Football américain","Baseball"}: return None
        h=h or fixture
    if not h: return None
    try:
        d=dt.date.fromisoformat(row["date_utc"])
        t=str(row.get("time_utc") or "").strip()
        if t:
            start=dt.datetime.fromisoformat(d.isoformat()+"T"+t.replace("Z","+00:00"))
            if not start.tzinfo: start=start.replace(tzinfo=UTC)
            start=start.astimezone(PARIS)
        else:
            # Date-only record: midnight is a storage sentinel, never a displayed kickoff.
            start=dt.datetime.combine(d,dt.time.min,PARIS)
        if not day-dt.timedelta(days=HISTORY)<=start.date()<day+dt.timedelta(days=HORIZON): return None
    except (ValueError,TypeError,KeyError): return None
    state=norm(row.get("status") or "")
    confirmed={"finished":"finished","completed":"finished","cancelled":"cancelled","canceled":"cancelled","postponed":"postponed"}.get(state)
    if not confirmed and start.date()<day: return None
    # The dataset's generic broadcast field does not establish French rights.
    # No channel or score is guessed.
    return dict(start=start.isoformat(),sport=sport,league=competition,home=h,away=a,channels=[],free=None,
                sources=["https://sporting-events.org/data/"+slug+"/"],note="Sporting Events · calendrier ouvert",
                origin="calendar",provider_id="open:"+hashlib.sha256((slug+"|"+start.isoformat()+"|"+h+"|"+a).encode()).hexdigest(),
                provider_status=confirmed,home_score=None,away_score=None,time_unknown=not bool(t))

def open_calendars(day):
    diag={"requests":0,"ok":0,"failed":0,"rows":0,"errors":{}}
    rows=[]
    for slug,sport in OPEN_DATASETS:
        diag["requests"]+=1
        try:
            url="https://sporting-events.org/data/"+slug+".json"
            with urlopen(Request(url,headers={"Accept":"application/json","User-Agent":"MatchOn/9.0"}),timeout=7) as res:
                doc=json.loads(res.read(4_000_000))
            if not isinstance(doc.get("events"),list): raise ValueError("invalid dataset")
            comp=str(doc.get("competition") or sport)
            parsed=[e for r in doc["events"] if (e:=open_dataset_row(r,sport,comp,slug,day))]
            rows.extend(parsed)
            diag["ok"]+=1
            diag["rows"]+=len(parsed)
        except Exception as exc:
            diag["failed"]+=1
            diag["errors"][slug]=type(exc).__name__+(" "+str(exc.code) if hasattr(exc,"code") else "")
        time.sleep(0.5)
    return rows,diag

# Public-domain football results (CC0). Date-only data must never invent a kickoff.
OPEN_FOOTBALL={"fr.1":"Ligue 1","en.1":"Premier League","en.2":"Championship","de.1":"Bundesliga","es.1":"Liga","it.1":"Serie A","nl.1":"Eredivisie","pt.1":"Liga Portugal"}
def openfootball_row(m, league, day, source):
    try:
        d=dt.date.fromisoformat(m["date"])
        h,a=m["team1"],m["team2"]
        if not isinstance(h,str) or not isinstance(a,str) or not h or not a: return None
        if not day-dt.timedelta(days=HISTORY)<=d<day+dt.timedelta(days=HORIZON): return None
        scores=m.get("score",{}).get("ft")
        final=isinstance(scores,list) and len(scores)==2 and all(type(x) is int and x>=0 for x in scores) and d<=day
        if d<day and not final: return None
        start=dt.datetime.combine(d,dt.time.min,PARIS)
        return dict(start=start.isoformat(),sport="Football",league=league,home=h,away=a,channels=[],free=None,sources=[source],note="OpenFootball · domaine public",origin="calendar",provider_id="of:"+hashlib.sha256((league+"|"+str(d)+"|"+h+"|"+a).encode()).hexdigest(),provider_status="finished" if final else None,home_score=scores[0] if final else None,away_score=scores[1] if final else None,time_unknown=True)
    except (ValueError,TypeError,KeyError,AttributeError): return None

def openfootball(day):
    y=day.year if day.month>=7 else day.year-1
    season=f"{y}-{str(y+1)[-2:]}"
    rows=[]; diag={"ok":0,"failed":0,"rows":0,"errors":{}}
    def read(item):
        code,league=item
        url="https://raw.githubusercontent.com/openfootball/football.json/master/"+season+"/"+code+".json"
        try:
            with urlopen(Request(url,headers={"Accept":"application/json","User-Agent":"MatchOn/11.0"}),timeout=7) as res: doc=json.loads(res.read(2_000_000))
            if not isinstance(doc.get("matches"),list): raise ValueError()
            return code,[e for m in doc["matches"] if (e:=openfootball_row(m,league,day,"https://github.com/openfootball/football.json"))],None
        except Exception as exc: return code,[],type(exc).__name__+(" "+str(exc.code) if hasattr(exc,"code") else "")
    with ThreadPoolExecutor(max_workers=3) as pool:
        for code,items,error in pool.map(read,OPEN_FOOTBALL.items()):
            if error: diag["failed"]+=1; diag["errors"][code]=error
            else: diag["ok"]+=1; rows.extend(items)
    diag["rows"]=len(rows)
    return rows,diag

def editorial_updates(day):
    # Versioned, manually verified French broadcast entries; never infer rights from league alone.
    path=ROOT/"broadcasts.json"
    try: records=json.loads(path.read_text(encoding="utf-8"))
    except (OSError,ValueError): return []
    out=[]
    for r in records if isinstance(records,list) else []:
        try:
            stamp=dt.datetime.fromisoformat(r["start"])
            if not stamp.tzinfo: continue
            start=stamp.astimezone(PARIS)
            if not day-dt.timedelta(days=HISTORY)<=start.date()<day+dt.timedelta(days=HORIZON): continue
            verified=dt.datetime.fromisoformat(r["verified_at"])
            if not verified.tzinfo or verified>dt.datetime.now(UTC) or dt.datetime.now(UTC)-verified>dt.timedelta(days=14): continue
            sport,h,a,league=r["sport"],r["home"],r.get("away",""),r["league"]
            channels=r["channels"]; source=r["source"]
            if sport not in SPORTS or not all(isinstance(x,str) and x.strip() for x in (h,league)) or not isinstance(a,str): continue
            if not isinstance(channels,list) or not channels or not all(isinstance(x,str) and x.strip() for x in channels): continue
            if not isinstance(source,str) or urlsplit(source).scheme!="https" or not urlsplit(source).hostname: continue
            out.append(dict(start=start.isoformat(),sport=sport,league=league,home=h,away=a,channels=channels,free=r.get("free") if type(r.get("free")) is bool else None,sources=[source],note="Diffusion vérifiée manuellement",origin="editorial",tv_verified=True,verified_at=verified.isoformat()))
        except (ValueError,TypeError,KeyError): continue
    return out

def merge_event(old,e):
    # A verified editorial listing supersedes unverified channel guesses.
    if e.get("tv_verified") and not old.get("tv_verified"):
        old["channels"]=list(dict.fromkeys(e.get("channels",[])))
    elif not old.get("tv_verified") or e.get("tv_verified"):
        old["channels"]=list(dict.fromkeys(old.get("channels",[])+e.get("channels",[])))
    old["sources"]=list(dict.fromkeys(old.get("sources",[])+e.get("sources",[])))
    if old["origin"]!=e["origin"]: old["origin"]="mixed"
    if e.get("tv_verified"): old["tv_verified"]=True; old["verified_at"]=e.get("verified_at")
    if type(e.get("free")) is bool and (old.get("free") is None or e.get("tv_verified")): old["free"]=e["free"]
    state=e.get("provider_status")
    if state and (old.get("provider_status")!="finished" or state=="finished"):
        old["provider_status"]=state
        if state=="finished" and all(type(e.get(k)) is int for k in ("home_score","away_score")):
            incoming=(e["home_score"],e["away_score"])
            previous=(old.get("home_score"),old.get("away_score"))
            if old.get("score_conflict") or all(type(x) is int for x in previous) and previous!=incoming:
                old["home_score"]=old["away_score"]=None
                old["score_conflict"]=True
            else: old["home_score"],old["away_score"]=incoming
    return old

def consolidate(rows):
    # Merge exact matches first; merge date-only entries only when the pairing is unique.
    out={}
    for e in rows:
        k=key(e)
        if k not in out: out[k]=dict(e)
        else: merge_event(out[k],e)
    same_day={}
    for k,e in out.items():
        group=(k[0],k[1][:10],k[2],k[3])
        same_day.setdefault(group,[]).append(k)
    for ks in same_day.values():
        dated=[k for k in ks if not out[k].get("time_unknown")]
        unknown=[k for k in ks if out[k].get("time_unknown")]
        if len(dated)==1:
            for k in unknown: merge_event(out[dated[0]],out.pop(k))
    return list(out.values())

def refresh(day):
    try:
        extra,fd=football_data(day)
        public,open_diag=open_calendars(day)
        of,of_diag=openfootball(day)
        extra+=public+of
        if extra:
            with LOCK: CACHE["rows"]=merge_cached(CACHE["rows"],extra,day)
        with LOCK:
            CACHE["diagnostics"]["open_calendars"]=open_diag
            CACHE["diagnostics"]["openfootball"]=of_diag
        rows,diag=fetch_tv(day)
        diag["football_data"]=fd
        diag["open_calendars"]=open_diag
        diag["openfootball"]=of_diag
        print("MatchOn sources:",json.dumps(diag,ensure_ascii=False),flush=True)
        rows+=extra
        with LOCK:
            CACHE["diagnostics"]=diag
            if diag["ok"] or extra:
                CACHE["rows"]=merge_cached(CACHE["rows"],rows,day)
                CACHE["updated"]=dt.datetime.now(PARIS).isoformat()
            CACHE["refreshing"]=False
    except Exception:
        with LOCK:
            CACHE["refreshing"]=False
            CACHE["diagnostics"]={"ok":0,"requests":0,"failed":1,"raw":0,"rejected":0}

def snapshot():
    now=dt.datetime.now(PARIS)
    day=now.date()
    with LOCK:
        if not CACHE["refreshing"] and (CACHE["day"]!=str(day) or time.monotonic()-CACHE["attempt"]>1800):
            CACHE.update(day=str(day),attempt=time.monotonic(),refreshing=True)
            threading.Thread(target=refresh,args=(day,),daemon=True).start()
        rows=list(CACHE["rows"])
        diag=dict(CACHE["diagnostics"])
        updated=CACHE["updated"]
        refreshing=CACHE["refreshing"]
    valid=[]
    for source in [*SEED,*rows,*editorial_updates(day)]:
        e=dict(source)
        try: d=dt.datetime.fromisoformat(e["start"]).astimezone(PARIS).date()
        except (ValueError,TypeError,KeyError): continue
        if day-dt.timedelta(days=HISTORY)<=d<day+dt.timedelta(days=HORIZON): valid.append(e)
    events=sorted(consolidate(valid),key=lambda e:(e["start"],e["sport"],e["home"]))
    for e in events:
        start=dt.datetime.fromisoformat(e["start"])
        end=start+dt.timedelta(minutes=DURATIONS.get(e["sport"],150))
        confirmed=e.get("provider_status")
        if confirmed=="ongoing" and now>start+dt.timedelta(hours=8): confirmed=None
        e["status"]=confirmed or (("upcoming" if start.date()>=day else "past") if e.get("time_unknown") else ("upcoming" if now<start else "ongoing" if now<end else "past"))
        e["status_confirmed"]=bool(confirmed)
        e["tv_verified"]=bool(e.get("tv_verified"))
        if e["status"]!="finished": e["home_score"]=e["away_score"]=None
    api_count=sum(e["origin"] in ("api","mixed","calendar") for e in events)
    return dict(generated_at=now.isoformat(),today=str(day),coverage="partial",horizon=HORIZON,history=HISTORY,trial=os.getenv("MATCHON_TRIAL","1")=="1",live_confirmed=any(e["status"]=="ongoing" and e["status_confirmed"] for e in events),diagnostics=diag,refreshing=refreshing,last_provider_success=updated,provider_events=api_count,editorial_events=sum(e["origin"] in ("editorial","mixed") for e in events),events=events)

# Subscription preview: deliberately accepts only Stripe test keys.
# No production charges until accounts, recovery, terms and billing tests are ready.
APP_URL="https://matchon-04m2.onrender.com"
def billing_config():
    key=os.getenv("STRIPE_SECRET_KEY","").strip()
    price=os.getenv("STRIPE_PRICE_ID","").strip()
    secret=os.getenv("MATCHON_SESSION_SECRET","").strip()
    return (key,price,secret) if key.startswith("sk_test_") and price.startswith("price_") and len(secret)>=32 else None

def stripe_call(path,params=None):
    cfg=billing_config()
    if not cfg: raise ValueError("billing disabled")
    req=Request("https://api.stripe.com/v1/"+path,data=urlencode(params).encode() if params is not None else None,
                headers={"Authorization":"Bearer "+cfg[0],"Content-Type":"application/x-www-form-urlencoded","Stripe-Version":"2024-06-20"})
    with urlopen(req,timeout=12) as res: return json.loads(res.read(1_000_000))

def signed(value):
    cfg=billing_config()
    if not cfg: raise ValueError("billing disabled")
    return value+"."+hmac.new(cfg[2].encode(),value.encode(),hashlib.sha256).hexdigest()

def cookie_value(headers,name):
    try:
        cfg=billing_config()
        if not cfg: return None
        cookies=SimpleCookie(headers.get("Cookie",""))
        v=cookies[name].value
        raw,sig=v.rsplit(".",1)
        if not hmac.compare_digest(signed(raw),v): return None
        return raw
    except (KeyError,ValueError,TypeError): return None

def sub_details(headers):
    sub=cookie_value(headers,"matchon_plus")
    if not sub or not re.fullmatch(r"sub_[A-Za-z0-9]+",sub): return None
    d=stripe_call("subscriptions/"+quote(sub,safe=""))
    if d.get("livemode") is not False: return None
    if not any(i.get("price",{}).get("id")==billing_config()[1] for i in d.get("items",{}).get("data",[])): return None
    return d

def active_sub(d):
    return bool(d and d.get("status") in ("active","trialing"))

def ics_escape(s):
    return str(s).replace(chr(92),chr(92)*2).replace(chr(13),"").replace(chr(10),chr(92)+"n").replace(";",chr(92)+";").replace(",",chr(92)+",")

def ics_file(events,minutes):
    lines=["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//MatchOn//Programme TV//FR","CALSCALE:GREGORIAN"]
    now=dt.datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for e in events:
        start=dt.datetime.fromisoformat(e["start"]).astimezone(UTC)
        if e.get("status")!="upcoming" or e.get("time_unknown") or start<=dt.datetime.now(UTC): continue
        uid=hashlib.sha256((e["sport"]+e["start"]+e["home"]+e["away"]).encode()).hexdigest()+"@matchon"
        title=e["home"]+(" – "+e["away"] if e["away"] else "")
        lines+=["BEGIN:VEVENT","UID:"+uid,"DTSTAMP:"+now,"DTSTART:"+start.strftime("%Y%m%dT%H%M%SZ"),"SUMMARY:"+ics_escape(title),
                "DESCRIPTION:"+ics_escape(e["league"]+" | "+(" / ".join(e["channels"]) or "Chaîne à confirmer"))]
        if minutes: lines+=["BEGIN:VALARM","TRIGGER:-PT"+str(minutes)+"M","ACTION:DISPLAY","DESCRIPTION:"+ics_escape(title),"END:VALARM"]
        lines+=["END:VEVENT"]
    lines+=["END:VCALENDAR"]
    return ("\r\n".join(lines)+"\r\n").encode()

class Handler(BaseHTTPRequestHandler):
    def log_request(self,code="-",size="-"):
        self.log_message("%s %s %s %s",self.command,urlsplit(self.path).path,code,size)
    def reply(self,status,payload,kind="application/json; charset=utf-8",extra=()):
        body=json.dumps(payload,ensure_ascii=False).encode() if isinstance(payload,dict) else payload
        self.send_response(status)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("X-Content-Type-Options","nosniff")
        for k,v in extra: self.send_header(k,v)
        self.end_headers()
        if self.command!="HEAD": self.wfile.write(body)
    def billing_status(self):
        try:
            d=sub_details(self.headers)
            self.reply(200,{"enabled":bool(billing_config()),"test":True,"active":active_sub(d),"customer":bool(d)})
        except Exception:
            self.reply(503,{"enabled":bool(billing_config()),"test":True,"active":False,"error":"Vérification indisponible"})
    def billing_return(self):
        try:
            sid=parse_qs(urlsplit(self.path).query).get("session_id",[""])[0]
            nonce=cookie_value(self.headers,"matchon_checkout")
            if not nonce or not re.fullmatch(r"cs_test_[A-Za-z0-9_]+",sid): raise ValueError()
            d=stripe_call("checkout/sessions/"+quote(sid,safe=""))
            sub=d.get("subscription")
            if d.get("livemode") is not False or d.get("mode")!="subscription" or d.get("status")!="complete" or d.get("client_reference_id")!=nonce or not isinstance(sub,str) or not re.fullmatch(r"sub_[A-Za-z0-9]+",sub): raise ValueError()
            details=stripe_call("subscriptions/"+quote(sub,safe=""))
            if not active_sub(details) or details.get("livemode") is not False or not any(i.get("price",{}).get("id")==billing_config()[1] for i in details.get("items",{}).get("data",[])): raise ValueError()
            self.reply(303,b"",extra=[("Location","/?plus=1"),("Set-Cookie","matchon_plus="+signed(sub)+"; Path=/; Max-Age=2592000; Secure; HttpOnly; SameSite=Lax"),("Set-Cookie","matchon_checkout=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax")])
        except Exception: self.reply(303,b"",extra=[("Location","/?plus=error")])
    def do_POST(self):
        path=urlsplit(self.path).path
        if self.headers.get("Origin")!=APP_URL:
            self.reply(403,{"error":"Origine refusée"}); return
        try:
            if path=="/api/plus/checkout":
                cfg=billing_config()
                if not cfg: self.reply(503,{"error":"Abonnement test non configuré"}); return
                if active_sub(sub_details(self.headers)): self.reply(409,{"error":"Abonnement déjà actif"}); return
                price=stripe_call("prices/"+quote(cfg[1],safe=""))
                if price.get("active") is not True or price.get("livemode") is not False or price.get("unit_amount")!=199 or price.get("currency")!="eur" or price.get("recurring",{}).get("interval")!="month" or price.get("recurring",{}).get("interval_count")!=1: raise ValueError("price mismatch")
                nonce=secrets.token_urlsafe(24)
                d=stripe_call("checkout/sessions",{"mode":"subscription","line_items[0][price]":cfg[1],"line_items[0][quantity]":"1","client_reference_id":nonce,"success_url":APP_URL+"/api/plus/return?session_id={CHECKOUT_SESSION_ID}","cancel_url":APP_URL+"/?plus=cancel"})
                u=d.get("url","")
                if urlsplit(u).scheme!="https" or urlsplit(u).hostname!="checkout.stripe.com": raise ValueError()
                self.reply(200,{"url":u},extra=[("Set-Cookie","matchon_checkout="+signed(nonce)+"; Path=/; Max-Age=86400; Secure; HttpOnly; SameSite=Lax")]); return
            if path=="/api/plus/recovery":
                d=sub_details(self.headers)
                if not active_sub(d): self.reply(403,{"error":"Abonnement test actif requis"}); return
                # Bearer recovery token, deliberately sandbox-only and short-lived.
                expires=int(time.time())+7*86400
                code=signed("recover:"+d["id"]+":"+str(expires))
                self.reply(200,{"code":code,"valid_days":7}); return
            if path=="/api/plus/restore":
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=2048: self.reply(400,{"error":"Code invalide"}); return
                payload=json.loads(self.rfile.read(size))
                code=payload.get("code","")
                if not billing_config() or not isinstance(code,str) or len(code)>512: raise ValueError()
                raw,sig=code.strip().rsplit(".",1)
                if not hmac.compare_digest(signed(raw),code.strip()): self.reply(403,{"error":"Code invalide"}); return
                purpose,sub,expires=raw.split(":")
                if purpose!="recover" or not re.fullmatch(r"sub_[A-Za-z0-9]+",sub) or not int(expires)>=int(time.time()): self.reply(403,{"error":"Code expiré ou invalide"}); return
                d=stripe_call("subscriptions/"+quote(sub,safe=""))
                if not active_sub(d) or d.get("livemode") is not False or not any(i.get("price",{}).get("id")==billing_config()[1] for i in d.get("items",{}).get("data",[])): self.reply(403,{"error":"Abonnement test inactif"}); return
                self.reply(200,{"restored":True},extra=[("Set-Cookie","matchon_plus="+signed(sub)+"; Path=/; Max-Age=2592000; Secure; HttpOnly; SameSite=Lax")]); return
            if path=="/api/plus/portal":
                d=sub_details(self.headers)
                if not d or not d.get("customer"): self.reply(403,{"error":"Aucun abonnement sur cet appareil"}); return
                p=stripe_call("billing_portal/sessions",{"customer":d["customer"],"return_url":APP_URL+"/?plus=1"})
                u=p.get("url","")
                if urlsplit(u).scheme!="https" or urlsplit(u).hostname!="billing.stripe.com": raise ValueError()
                self.reply(200,{"url":u}); return
            if path=="/api/plus/export":
                if not active_sub(sub_details(self.headers)): self.reply(403,{"error":"Abonnement test actif requis"}); return
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=65536: self.reply(400,{"error":"Sélection invalide"}); return
                p=json.loads(self.rfile.read(size))
                mins=p.get("minutes",15)
                if mins not in (0,5,15,30,60): raise ValueError()
                keys=p.get("events",[])
                if not isinstance(keys,list) or len(keys)>200 or not all(isinstance(k,str) for k in keys): raise ValueError()
                selected=set(keys)
                rows=[e for e in snapshot()["events"] if "event:"+"|".join([e["sport"],e["start"],e["home"],e["away"]]) in selected]
                self.reply(200,ics_file(rows,mins),"text/calendar; charset=utf-8",[("Content-Disposition",'attachment; filename="matchon-programme.ics"')]); return
            self.reply(404,{"error":"Introuvable"})
        except Exception:
            self.reply(503,{"error":"Service indisponible ou configuration invalide"})
    def do_HEAD(self):
        self.do_GET()
    def do_GET(self):
        path=urlsplit(self.path).path
        files={"/":("hosted.html","text/html; charset=utf-8"),"/apercu":("index.html","text/html; charset=utf-8"),"/app.js":("app.js","text/javascript; charset=utf-8"),"/manifest.webmanifest":("manifest.webmanifest","application/manifest+json"),"/icon.svg":("icon.svg","image/svg+xml"),"/sw.js":("sw.js","text/javascript; charset=utf-8")}
        if path=="/api/plus/status": self.billing_status(); return
        if path=="/api/plus/return" and self.command=="GET": self.billing_return(); return
        if path=="/api/health":
            body=json.dumps({"running":True,"version":"11.0-hosted","editorial_seed":len(SEED),"trial":os.getenv("MATCHON_TRIAL","1")=="1"}).encode()
            mime="application/json"
        elif path=="/api/programme":
            body=json.dumps(snapshot(),ensure_ascii=False).encode()
            mime="application/json; charset=utf-8"
        elif path in files:
            name,mime=files[path]
            body=(ROOT/name).read_bytes()
        else:
            self.send_error(404); return
        self.send_response(200)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","same-origin")
        self.end_headers()
        if self.command!="HEAD": self.wfile.write(body)

def selftest():
    today=dt.datetime.now(PARIS).date()
    def event(home="Marseille",away="Lyon",unknown=False,**kw):
        base=dict(start=dt.datetime.combine(today+dt.timedelta(days=1),dt.time(0 if unknown else 21),PARIS).isoformat(),sport="Football",league="Ligue 1",home=home,away=away,channels=[],sources=[],origin="calendar",time_unknown=unknown,provider_status=None,home_score=None,away_score=None,free=None)
        return dict(base,**kw)
    assert score_fields({"strStatus":"FT","intHomeScore":"0","intAwayScore":"2"})["home_score"]==0
    assert score_fields({"strStatus":"HT","intHomeScore":"1","intAwayScore":"1"})["home_score"] is None
    assert len(consolidate([event(),event(home="Olympique de Marseille",unknown=True)]))==1
    assert not consolidate([event(),event(home="Olympique de Marseille",unknown=True)])[0]["time_unknown"]
    assert len(consolidate([event(),event(away="Nice",unknown=True)]))==2
    merged=consolidate([event(channels=["CANAL+"],origin="editorial"),event(unknown=True,provider_status="finished",home_score=0,away_score=1)])[0]
    assert merged["channels"]==["CANAL+"] and merged["home_score"]==0
    row=openfootball_row({"date":today.isoformat(),"team1":"A","team2":"B","score":{"ft":[0,0]}},"Test",today,"https://github.com/openfootball/football.json")
    assert row and row["provider_status"]=="finished" and row["time_unknown"] and row["home_score"]==0
    assert openfootball_row({"date":(today-dt.timedelta(days=1)).isoformat(),"team1":"A","team2":"B"},"Test",today,"https://github.com/openfootball/football.json") is None
    assert openfootball_row({"date":(today+dt.timedelta(days=1)).isoformat(),"team1":"A","team2":"B","score":{"ft":[1,2]}},"Test",today,"https://github.com/openfootball/football.json")["provider_status"] is None
    cal=ics_file([event(status="upcoming"),event(unknown=True,status="upcoming")],15).decode()
    assert cal.count("BEGIN:VEVENT")==1 and "TRIGGER:-PT15M" in cal
    assert not active_sub({"status":"past_due"}) and active_sub({"status":"active"})
    assert not billing_config() or billing_config()[0].startswith("sk_test_")
    v=event(channels=["CANAL+"],tv_verified=True,origin="editorial")
    assert consolidate([event(channels=["Autre"]),v])[0]["channels"]==["CANAL+"]
    assert consolidate([v,event(channels=["Autre"])])[0]["channels"]==["CANAL+"]
    conflicting=consolidate([event(provider_status="finished",home_score=1,away_score=0),event(provider_status="finished",home_score=2,away_score=0)])[0]
    assert conflicting["score_conflict"] and conflicting["home_score"] is None
    print("MatchOn V11: contrôles backend OK (hors réseau)",flush=True)

if __name__=="__main__":
    selftest()
    port=int(os.environ.get("PORT","8080"))
    print(f"MatchOn: {len(SEED)} rendez-vous éditoriaux; port {port}",flush=True)
    ThreadingHTTPServer(("0.0.0.0",port),Handler).serve_forever()
