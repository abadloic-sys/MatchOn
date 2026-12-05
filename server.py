"""MatchOn: serveur de test, aucune cle privee dans le depot."""
import os, json, re, time, threading, datetime as dt, html, unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.parse import urlencode, quote, urlsplit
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
            if consecutive_failures>=5: break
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
                origin="calendar",provider_id="open:"+str(row.get("url") or (slug+":"+str(row.get("match")))),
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

def refresh(day):
    try:
        extra,fd=football_data(day)
        public,open_diag=open_calendars(day)
        extra+=public
        if extra:
            with LOCK: CACHE["rows"]=merge_cached(CACHE["rows"],extra,day)
        with LOCK:
            CACHE["diagnostics"]["open_calendars"]=open_diag
        rows,diag=fetch_tv(day)
        diag["football_data"]=fd
        diag["open_calendars"]=open_diag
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
    out={}
    ids={}
    for source in [*SEED,*rows]:
        e=dict(source)
        try: d=dt.datetime.fromisoformat(e["start"]).astimezone(PARIS).date()
        except ValueError: continue
        if not day-dt.timedelta(days=HISTORY)<=d<day+dt.timedelta(days=HORIZON): continue
        k=key(e)
        pid=e.get("provider_id")
        if pid and pid in ids: k=ids[pid]
        if k in out:
            old=out[k]
            old["channels"]=list(dict.fromkeys(old["channels"]+e["channels"]))
            old["sources"]=list(dict.fromkeys(old["sources"]+e["sources"]))
            if old["origin"]!=e["origin"]: old["origin"]="mixed"
            if e.get("provider_status") and (old.get("provider_status")!="finished" or e["provider_status"]=="finished"):
                for field in ("provider_status","home_score","away_score"): old[field]=e.get(field)
        else: out[k]=e
        if pid: ids[pid]=k
    events=sorted(out.values(),key=lambda e:(e["start"],e["sport"],e["home"]))
    for e in events:
        start=dt.datetime.fromisoformat(e["start"])
        end=start+dt.timedelta(minutes=DURATIONS.get(e["sport"],150))
        confirmed=e.get("provider_status")
        if confirmed=="ongoing" and now>start+dt.timedelta(hours=8): confirmed=None
        e["status"]=confirmed or (("upcoming" if start.date()>=day else "past") if e.get("time_unknown") else ("upcoming" if now<start else "ongoing" if now<end else "past"))
        e["status_confirmed"]=bool(confirmed)
        if e["status"]!="finished": e["home_score"]=e["away_score"]=None
    api_count=sum(e["origin"] in ("api","mixed","calendar") for e in events)
    return dict(generated_at=now.isoformat(),today=str(day),coverage="partial",horizon=HORIZON,history=HISTORY,trial=os.getenv("MATCHON_TRIAL","1")=="1",live_confirmed=False,diagnostics=diag,refreshing=refreshing,last_provider_success=updated,provider_events=api_count,editorial_events=sum(e["origin"] in ("editorial","mixed") for e in events),events=events)

class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.do_GET()
    def do_GET(self):
        path=urlsplit(self.path).path
        files={"/":("hosted.html","text/html; charset=utf-8"),"/apercu":("index.html","text/html; charset=utf-8"),"/app.js":("app.js","text/javascript; charset=utf-8"),"/manifest.webmanifest":("manifest.webmanifest","application/manifest+json"),"/icon.svg":("icon.svg","image/svg+xml"),"/sw.js":("sw.js","text/javascript; charset=utf-8")}
        if path=="/api/health":
            body=json.dumps({"running":True,"version":"9.0-hosted","editorial_seed":len(SEED),"trial":os.getenv("MATCHON_TRIAL","1")=="1"}).encode()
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

if __name__=="__main__":
    port=int(os.environ.get("PORT","8080"))
    print(f"MatchOn: {len(SEED)} rendez-vous éditoriaux; port {port}",flush=True)
    ThreadingHTTPServer(("0.0.0.0",port),Handler).serve_forever()
