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
DURATIONS = {"Football":120,"Basketball":150,"Hockey":160,"Rugby":115,"Handball":105,"Tennis":180,"Formule 1":150,"MotoGP":90,"Football américain":210}
def text(s):
    return html.unescape(re.sub(r"<[^>]*>","",s)).strip()
def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKD",str(s).casefold()) if c.isalnum())
def key(e):
    return (e["sport"], e["start"][:16], norm(e["home"]), norm(e["away"]))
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
def tv_row(row):
    if norm(row.get("strCountry","")) not in ("france","fr"): return None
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
    if not(ts and sport and name and ch): return None
    try:
        if "T" not in str(ts) and " " not in str(ts): return None
        start=dt.datetime.fromisoformat(str(ts).replace("Z","+00:00"))
        if not start.tzinfo: start=start.replace(tzinfo=UTC)
        start=start.astimezone(PARIS)
    except (ValueError,TypeError): return None
    parts=re.split(r"\s+(?:vs\.?|v\.?|–|—)\s+",name,maxsplit=1,flags=re.I)
    return dict(start=start.isoformat(),sport=sport,league=str(row.get("strLeague") or "Compétition non renseignée"),home=str(row.get("strHomeTeam") or parts[0]),away=str(row.get("strAwayTeam") or (parts[1] if len(parts)>1 else "")),channels=[ch],free=None,sources=["https://www.thesportsdb.com/"],note="Diffuseur contributif · horaire et accès à vérifier",origin="api",provider_id=str(row.get("idEvent") or ""))

def fetch_tv(day):
    private=os.getenv("THESPORTSDB_KEY","").strip()
    trial=os.getenv("MATCHON_TRIAL","1")=="1"
    if not trial and not private: return [],dict(requests=0,ok=0,failed=0,raw=0,rejected=0,disabled=True)
    api_key=private or "123"
    queries=[(day+dt.timedelta(days=i),s) for i in (range(-1,1) if trial else range(-1,7)) for s in (TEST_SPORTS if trial else [""])]
    def one(q):
        date,sport=q
        params={"d":date.isoformat(),"a":"France"}
        if sport: params["s"]=sport
        try:
            url="https://www.thesportsdb.com/api/v1/json/"+quote(api_key,safe="")+"/eventstv.php?"+urlencode(params)
            with urlopen(Request(url,headers={"Accept":"application/json","User-Agent":"MatchOn/7.0"}),timeout=7) as r:
                data=json.loads(r.read(6_000_000))
            if not isinstance(data,dict): raise ValueError()
            raw=data.get("tvevents",data.get("tv",[]))
            if raw is None: raw=[]
            if not isinstance(raw,list) or not any(k in data for k in ("tvevents","tv")): raise ValueError()
            rows=[e for x in raw if isinstance(x,dict) and (e:=tv_row(x))]
            return rows,1,0,len(raw),len(raw)-len(rows)
        except Exception:
            return [],0,1,0,0
    with ThreadPoolExecutor(max_workers=2 if trial else 4) as pool:
        out=list(pool.map(one,queries))
    rows=[e for part,*_ in out for e in part]
    return rows,dict(requests=len(queries),ok=sum(x[1] for x in out),failed=sum(x[2] for x in out),raw=sum(x[3] for x in out),rejected=sum(x[4] for x in out),trial=trial)

def refresh(day):
    try:
        rows,diag=fetch_tv(day)
        with LOCK:
            CACHE["diagnostics"]=diag
            if diag["ok"]:
                CACHE["rows"]=rows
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
        if not day<=d<day+dt.timedelta(days=7): continue
        k=key(e)
        pid=e.get("provider_id")
        if pid and pid in ids: k=ids[pid]
        if k in out:
            old=out[k]
            old["channels"]=list(dict.fromkeys(old["channels"]+e["channels"]))
            old["sources"]=list(dict.fromkeys(old["sources"]+e["sources"]))
            old["origin"]="mixed"
        else: out[k]=e
        if pid: ids[pid]=k
    events=sorted(out.values(),key=lambda e:(e["start"],e["sport"],e["home"]))
    for e in events:
        start=dt.datetime.fromisoformat(e["start"])
        end=start+dt.timedelta(minutes=DURATIONS.get(e["sport"],150))
        e["status"]="upcoming" if now<start else "ongoing" if now<end else "past"
    api_count=sum(e["origin"] in ("api","mixed") for e in events)
    return dict(generated_at=now.isoformat(),today=str(day),coverage="partial",trial=os.getenv("MATCHON_TRIAL","1")=="1",live_confirmed=False,diagnostics=diag,refreshing=refreshing,last_provider_success=updated,provider_events=api_count,editorial_events=sum(e["origin"] in ("editorial","mixed") for e in events),events=events)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path=urlsplit(self.path).path
        files={"/":("hosted.html","text/html; charset=utf-8"),"/apercu":("index.html","text/html; charset=utf-8"),"/app.js":("app.js","text/javascript; charset=utf-8"),"/manifest.webmanifest":("manifest.webmanifest","application/manifest+json"),"/icon.svg":("icon.svg","image/svg+xml"),"/sw.js":("sw.js","text/javascript; charset=utf-8")}
        if path=="/api/health":
            body=json.dumps({"running":True,"version":"7.0-hosted","editorial_seed":len(SEED),"trial":os.getenv("MATCHON_TRIAL","1")=="1"}).encode()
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
        self.wfile.write(body)

if __name__=="__main__":
    port=int(os.environ.get("PORT","8080"))
    print(f"MatchOn: {len(SEED)} rendez-vous éditoriaux; port {port}",flush=True)
    ThreadingHTTPServer(("0.0.0.0",port),Handler).serve_forever()
