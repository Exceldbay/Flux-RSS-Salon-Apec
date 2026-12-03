from pathlib import Path
from urllib.parse import quote_plus, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unicodedata

import feedparser
import pandas as pd
import requests
import yaml
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from ia import (
    analyser_resultat_38_analyste,
    arbitrer_top_31,
    preanalyser_geographie,
    DEPARTEMENTS_CIBLES,
)
from sources_externes import collecter_sources_externes
from teams import construire_resume_teams, envoyer_teams, sauvegarder_payload

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
OUTPUT = ROOT / "output"

ANNEE_CIBLE = 2027
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "16"))
TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "12"))
MAX_RETRIES = int(os.getenv("HTTP_RETRIES", "2"))
MAX_IA_38 = int(os.getenv("MAX_GEMINI_38_ANALYSES", "8"))
COOLDOWN_38_SECONDS = float(os.getenv("GEMINI_38_COOLDOWN_SECONDS", "2"))
COOLDOWN_31_SECONDS = float(os.getenv("GEMINI_31_COOLDOWN_SECONDS", "0"))
MAX_BACKOFF = float(os.getenv("GEMINI_MAX_BACKOFF", "40"))

NOMS_DEPARTEMENTS = {
    "16":"charente", "17":"charente-maritime", "19":"corrèze", "23":"creuse",
    "79":"deux-sèvres", "86":"vienne", "87":"haute-vienne",
}

# Catalogue volontairement fixe : pas de génération massive de requêtes.
REQUETES_RSS_PREDEFINIES = [
    ("emploi", '"forum emploi"'),
    ("emploi", '"salon emploi"'),
    ("emploi", '"forum emploi cadres"'),
    ("emploi", '"salon emploi cadres"'),
    ("emploi", '"recrutement cadres"'),
    ("emploi", '"job dating" cadres'),
    ("emploi", '"forum recrutement"'),
    ("emploi", '"salon recrutement"'),
    ("emploi", '"rencontre entreprises"'),
    ("emploi", '"forum entreprises"'),
    ("emploi", '"rencontre entreprises" étudiants'),
    ("emploi", '"forum entreprises" étudiants'),
    ("emploi", '"forum emploi formation"'),
    ("emploi", '"salon emploi formation"'),
    ("emploi", '"forum alternance" supérieur'),
    ("superieur", '"portes ouvertes" université'),
    ("superieur", '"portes ouvertes" "enseignement supérieur"'),
    ("superieur", '"portes ouvertes" "école d’ingénieurs"'),
    ("superieur", '"portes ouvertes" "école de commerce"'),
    ("superieur", '"rencontre entreprises" étudiants'),
    ("superieur", '"forum entreprises" étudiants'),
    ("superieur", '"journée carrières" étudiants'),
    ("superieur", '"alumni" entreprises'),
]

TERMES_APEC = [
    "cadre", "cadres", "jeune diplômé", "jeunes diplômés", "bac+5", "master",
    "recrutement", "recruteur", "recruteurs", "entreprises", "employeurs",
    "carrière", "carrières", "emploi cadre", "relations entreprises", "career",
    "job dating", "forum entreprises", "rencontre entreprises", "alumni",
    "insertion professionnelle", "évolution professionnelle",
]
EXCLUSIONS = [
    "lycée", "lyceen", "lycéen", "collège", "college", "avant bac", "bac pro",
    "cci", "chambre de commerce et d'industrie", "salon des seniors", "salon senior",
    "salon du vin", "salon des vins", "brocante", "marché de noël", "marché de noel",
]
BRUIT = ["politique", "élection", "election", "grève", "greve", "manifestation", "chantier", "budget", "polémique", "polemiques"]

thread_local = __import__("threading").local()


def load_yaml(name, optional=False):
    path = CONFIG / name
    if not path.exists():
        if optional: return {}
        raise FileNotFoundError(path)
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def norm(v):
    s = unicodedata.normalize("NFKD", str(v or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def clean(v):
    return " ".join(str(v or "").replace("\n", " ").split())


def get_session():
    if not hasattr(thread_local, "session"):
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS, max_retries=0)
        s.mount("http://", adapter); s.mount("https://", adapter)
        s.headers.update({"User-Agent":"Mozilla/5.0 (compatible; Flux-RSS-Salon-Apec/clean-v1)"})
        thread_local.session = s
    return thread_local.session


def construire_requetes(departements):
    sorties=[]
    source_deps = departements.get("departements", {}) if isinstance(departements, dict) else {}
    for code, nom in source_deps.items():
        code=str(code)
        if code not in DEPARTEMENTS_CIBLES: continue
        for famille, q in REQUETES_RSS_PREDEFINIES:
            sorties.append({
                "requete":q, "mot_cle":q, "famille":famille, "categorie":famille,
                "departement":code, "nom_departement":NOMS_DEPARTEMENTS[code], "annee":ANNEE_CIBLE,
                "id_requete":f"{code}|{famille}|{q}",
            })
    print(f"Catalogue RSS : {len(REQUETES_RSS_PREDEFINIES)} requêtes fixes × {len(source_deps)} départements = {len(sorties)}")
    return sorties


def rechercher_google_news(q):
    texte=f'{q["mot_cle"]} "{q["nom_departement"]}" {ANNEE_CIBLE}'
    url="https://news.google.com/rss/search?q=" + quote_plus(texte)
    url += "&hl=fr&gl=FR&ceid=FR:fr"
    last=""
    for attempt in range(MAX_RETRIES):
        try:
            r=get_session().get(url, timeout=TIMEOUT); r.raise_for_status()
            feed=feedparser.parse(r.content)
            out=[]
            for a in feed.entries:
                title=clean(a.get("title")); link=a.get("link","").strip()
                if not title or not link: continue
                source=(a.get("source",{}) or {}).get("title","") if hasattr(a,"get") else ""
                desc=BeautifulSoup(a.get("summary") or a.get("description") or "", "lxml").get_text(" ",strip=True)
                out.append({
                    "titre":title,"url":link,"source":source,"sources_trouvees":source,
                    "description":clean(desc),"date_publication":a.get("published","").strip(),
                    "departement":q["departement"],"nom_departement":q["nom_departement"],
                    "annee_recherchee":ANNEE_CIBLE,"categorie":q["categorie"],"categorie_numero":1 if q["famille"]=="superieur" else 2,
                    "mot_cle":q["mot_cle"],"origine":"google_news","niveau_source":4,"id_requete":q["id_requete"],
                })
            return out, ""
        except Exception as e:
            last=f"{type(e).__name__}: {e}"
            if attempt < MAX_RETRIES-1: time.sleep(.5)
    return [], last


def collecter(requetes):
    resultats=[]; erreurs=0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures=[ex.submit(rechercher_google_news,q) for q in requetes]
        for i,f in enumerate(as_completed(futures),1):
            try:
                lot,err=f.result(); resultats.extend(lot); erreurs += bool(err)
            except Exception: erreurs+=1
            if i%20==0 or i==len(futures): print(f"RSS : {i}/{len(futures)} | {len(resultats)} résultats | {erreurs} erreurs")
    return resultats, erreurs


def decoder_google_news(candidats):
    try:
        from googlenewsdecoder import gnewsdecoder
    except Exception:
        print("⚠️ googlenewsdecoder absent : les liens Google News resteront tels quels.")
        return
    c=[x for x in candidats if "news.google.com" in str(x.get("url",""))]
    for i in range(0,len(c),20):
        lot=c[i:i+20]
        try:
            reps=gnewsdecoder([x["url"] for x in lot], timeout=15)
            for item,rep in zip(lot,reps):
                if isinstance(rep,dict) and rep.get("success") and rep.get("decoded_url"):
                    item["url_reelle"]=rep["decoded_url"]
        except Exception as e: print(f"⚠️ Décodage Google News : {type(e).__name__}")


def extraire_page(c):
    url=c.get("url_reelle") or c.get("url")
    if not url or "news.google.com" in url: return c
    try:
        rep=get_session().get(url,timeout=TIMEOUT,allow_redirects=True); rep.raise_for_status()
        soup=BeautifulSoup(rep.content,"lxml")
        title=(soup.find("meta",property="og:title") or {}).get("content","") if soup.find("meta",property="og:title") else ""
        title=clean(title) or clean(soup.title.get_text(" ",strip=True) if soup.title else "")
        desc=""
        for attrs in ({"property":"og:description"},{"name":"description"}):
            tag=soup.find("meta",attrs=attrs)
            if tag and tag.get("content"): desc=clean(tag["content"]); break
        for b in soup(["script","style","nav","footer","header","aside","form","noscript","iframe"]): b.decompose()
        zone=soup.find("article") or soup.find("main") or soup.body or soup
        paragraphs=[clean(p.get_text(" ",strip=True)) for p in zone.find_all(["h1","h2","h3","p","li"]) if len(p.get_text(" ",strip=True))>25]
        body=clean(" ".join(paragraphs))[:3500]
        # JSON-LD = meilleure preuve pour date et lieu.
        date_evt=""; lieu=""; org=""
        for tag in soup.find_all("script",attrs={"type":"application/ld+json"}):
            try: data=json.loads(tag.string or tag.get_text() or "")
            except Exception: continue
            objs=data if isinstance(data,list) else [data]
            for o in objs:
                if not isinstance(o,dict): continue
                typ=str(o.get("@type","")).lower()
                if "event" in typ or "event" in str(o).lower():
                    date_evt=date_evt or str(o.get("startDate") or "")
                    loc=o.get("location") or {}
                    if isinstance(loc,dict):
                        addr=loc.get("address") or {}
                        lieu=lieu or clean(" ".join(str(x) for x in [loc.get("name",""), addr.get("streetAddress","") if isinstance(addr,dict) else "", addr.get("postalCode","") if isinstance(addr,dict) else "", addr.get("addressLocality","") if isinstance(addr,dict) else ""]))
                    orgv=o.get("organizer") or {}
                    org=org or (clean(orgv.get("name","") if isinstance(orgv,dict) else str(orgv)))
        c.update({"url_finale":rep.url,"titre_page":title,"description_page":desc,"extrait_page":body,
                  "date_evenement_page":date_evt,"lieu_page":lieu,"organisateur_page":org,"page_enrichie":"OUI"})
    except Exception as e:
        c.update({"page_enrichie":"NON","erreur_enrichissement":f"{type(e).__name__}: {str(e)[:250]}"})
    return c


def dedoublonner(rs):
    seen={}; out=[]
    for r in rs:
        key=(r.get("url_reelle") or r.get("url_finale") or r.get("url") or "").split("#")[0].lower().rstrip("/")
        if not key:
            key=norm(r.get("titre_page") or r.get("titre"))
        if key in seen:
            old=seen[key]
            # priorité à la page déjà enrichie et aux sources officielles.
            if r.get("page_enrichie")=="OUI" and old.get("page_enrichie")!="OUI":
                out[out.index(old)]=r; seen[key]=r
            continue
        seen[key]=r; out.append(r)
    return out


def detect_2027(r):
    text=" ".join(str(r.get(k,"") or "") for k in ("titre","description","titre_page","description_page","extrait_page","date_evenement_page"))
    return "2027" in text


def exclusion(r):
    text=norm(" ".join(str(r.get(k,"") or "") for k in ("titre","description","titre_page","description_page","extrait_page","lieu_page","organisateur_page")))
    found=[]
    for x in EXCLUSIONS:
        if re.search(r"(?<![a-z0-9])"+re.escape(norm(x))+r"(?![a-z0-9])",text): found.append(x)
    return found


def est_evenement(r):
    text=norm(" ".join(str(r.get(k,"") or "") for k in ("titre","description","titre_page","description_page","extrait_page")))
    mots=("forum","salon","job dating","jobdating","portes ouvertes","porte ouverte","rencontre","recrutement","alumni","career","carrière","emploi","entreprises","table ronde","conférence","networking","journée")
    return any(m in text for m in mots)


def apec_fit(r):
    text=norm(" ".join(str(r.get(k,"") or "") for k in ("titre","description","titre_page","description_page","extrait_page")))
    hits=[]
    for term in TERMES_APEC:
        if norm(term) in text and term not in hits: hits.append(term)
    score=min(60, len(hits)*7)
    if any(x in text for x in ("recrutement cadres","forum emploi cadres","salon emploi cadres","emploi cadre","relations entreprises")): score+=20
    if any(x in text for x in ("bac+5","master","alumni","jeunes diplômés","enseignement supérieur")): score+=10
    if any(x in text for x in ("entreprises","recruteurs","employeurs")): score+=10
    return min(100,score), hits


def qualifier(rs):
    keep=[]; rejects=[]
    for r in rs:
        if not detect_2027(r): rejects.append((r,"2027 non démontré")); continue
        if not est_evenement(r): rejects.append((r,"pas un événement identifiable")); continue
        ex=exclusion(r)
        if ex: rejects.append((r,"exclusion: "+", ".join(ex[:3]))); continue
        geo=preanalyser_geographie(r); r.update({"geographie_verifiee":geo["decision"],"geo_preuve":geo["preuve"]})
        if geo["decision"]=="GEO_HORS_CIBLE": rejects.append((r,"géographie hors cible")); continue
        # Ambigu = conservé pour ne pas perdre un événement réel, mais fortement déclassé.
        score,hits=apec_fit(r); r["apec_fit_python"]=score; r["signaux_apec"]="; ".join(hits)
        r["score_python"]=score + (15 if geo["decision"]=="GEO_CIBLE_CONFIRMEE" else 0)
        r["annee_detectee"]="2027"; r["periode"]="2027"; r["hors_periode"]="NON"; r["hors_geographie"]="NON"
        keep.append(r)
    keep.sort(key=lambda x:(int(x.get("score_python",0)), x.get("niveau_source",0)), reverse=True)
    return keep,rejects


def event_id(r):
    base="|".join(str(r.get(k,"")) for k in ("url_reelle","url_finale","url","titre_page","titre","departement"))
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


def enrichir(r):
    return extraire_page(r)


def appel_38_avec_backoff(r):
    dernier=None
    for n in range(3):
        if n: time.sleep(min(MAX_BACKOFF, 2 ** (n+1)))
        d=analyser_resultat_38_analyste(r)
        if d.get("decision_ia_38")!="IA_INDISPONIBLE": return d
        dernier=d
        if d.get("erreur_ia_type") not in {"HTTP_429_QUOTA","HTTP_503_UNAVAILABLE","TIMEOUT"}: break
    return dernier or {}


def appliquer_ia(candidats):
    global LAST_IA_STATS
    LAST_IA_STATS={"appels_38":0,"appels_31":0,"erreurs_429":0,"erreurs_503":0,"candidats_non_analyses_quota":0}
    candidats=sorted(candidats,key=lambda r:r.get("score_python",0),reverse=True)
    top=candidats[:MAX_IA_38]
    print(f"IA : {len(candidats)} candidats qualifiés | TOP {len(top)} pour Gemini 3.8")
    analysed=[]
    last=0.0
    for i,r in enumerate(top,1):
        wait=COOLDOWN_38_SECONDS-(time.time()-last)
        if wait>0: time.sleep(wait)
        r["event_id"]=event_id(r)
        d=appel_38_avec_backoff(r); LAST_IA_STATS["appels_38"]+=1; last=time.time(); r.update(d)
        analysed.append(r)
        typ=d.get("erreur_ia_type","")
        if typ=="HTTP_429_QUOTA": LAST_IA_STATS["erreurs_429"]+=1
        if typ=="HTTP_503_UNAVAILABLE": LAST_IA_STATS["erreurs_503"]+=1
        print(f"3.8 {i}/{len(top)} : {r.get('decision_ia_38')} | {r.get('titre_page') or r.get('titre','')[:90]}")

    disponibles=[r for r in analysed if r.get("decision_ia_38")!="IA_INDISPONIBLE"]
    arb={"classement":[]}
    if disponibles:
        if COOLDOWN_31_SECONDS>0: time.sleep(COOLDOWN_31_SECONDS)
        arb=arbitrer_top_31(disponibles); LAST_IA_STATS["appels_31"]=1
    byrank={int(x.get("rang_source")):x for x in arb.get("classement",[]) if str(x.get("rang_source","")).isdigit()}
    for i,r in enumerate(disponibles,1):
        x=byrank.get(i)
        if x:
            r["decision_ia"]=x["decision_finale"]; r["confiance_ia"]=x["score_final"]
            r["raison_ia"]=x.get("raison_finale",""); r["preuve_decisive_31"]=x.get("preuve_decisive","")
            r["score_final"]=x["score_final"]; r["priorite_31"]=x["priorite"]
        else:
            r["decision_ia"]=r.get("decision_ia_38","A_VERIFIER"); r["confiance_ia"]=r.get("confiance_ia_38",0); r["raison_ia"]=r.get("raison_ia_38","")
        # Contrôle géographique final : l'IA ne peut pas réhabiliter un hors-zone.
        geo=preanalyser_geographie(r)
        if geo["decision"]=="GEO_HORS_CIBLE": r["decision_ia"]="NON_PERTINENT"; r["hors_geographie"]="OUI"; r["geographie_corrigee"]="OUI"
        else: r["hors_geographie"]="NON"; r["geographie_corrigee"]="NON"
    return analysed


COLONNES_BASE=[
"titre","url","source","sources_trouvees","description","url_finale","url_reelle","titre_page","description_page","extrait_page","date_evenement_page","lieu_page","organisateur_page","page_enrichie","erreur_enrichissement","date_publication","departement","nom_departement","annee_recherchee","categorie_numero","categorie","mot_cle","origine","niveau_source","score","statut","raison","motif","evenement_detecte","preuve_evenement","priorite_2027","geographie_verifiee","annee_detectee","periode","hors_periode","hors_perimetre","hors_geographie","decision_ia","confiance_ia","raison_ia","categorie_ia","date_ia","departement_ia","erreur_ia_type","geographie_corrigee","ia_analyse","memoire_ia","date_ia_memoire","statut_final","date_collecte","score_python","apec_fit_python","signaux_apec","geo_preuve","event_id",
"decision_ia_38","confiance_ia_38","raison_ia_38","resume_evenement_38","type_evenement_38","objectif_38","public_reel_38","entreprises_recruteurs_38","date_2027_38","lieu_38","organisateur_38","modalites_38","mission_apec_1_evolution","mission_apec_1_analyse","mission_apec_2_recrutement","mission_apec_2_analyse","mission_apec_3_eclairage","mission_apec_3_analyse","apec_opportunite_niveau","apec_opportunite_action","apec_opportunite_pourquoi","apec_ecarts_limites","apec_preuve_decisive","preuve_decisive_31","score_final","priorite_31"
]


def sauvegarder(pertinents,a_verifier,non_pertinents,bruts):
    DATA.mkdir(exist_ok=True); OUTPUT.mkdir(exist_ok=True)
    useful=pertinents+a_verifier
    rejected=non_pertinents
    allrows=useful+rejected
    date=datetime.now().isoformat(timespec="seconds")
    for r in allrows:
        r["date_collecte"]=date
        r.setdefault("ia_analyse","OUI" if r.get("decision_ia") else "NON")
        r.setdefault("statut_final",r.get("decision_ia",r.get("statut","")))
        r.setdefault("score",r.get("score_final",r.get("score_python",0)))
        r.setdefault("statut",r.get("decision_ia", "A_VERIFIER"))
    df=pd.DataFrame(allrows)
    for c in COLONNES_BASE:
        if c not in df.columns: df[c]=""
    df=df[COLONNES_BASE]
    df.to_csv(DATA/"resultats_ia.csv",index=False,encoding="utf-8-sig")
    pd.DataFrame(rejected).to_csv(DATA/"audit_rejets.csv",index=False,encoding="utf-8-sig")
    pd.DataFrame(useful).to_csv(OUTPUT/"resultats_ia_run.csv",index=False,encoding="utf-8-sig")
    print(f"Sauvegarde : {len(pertinents)} pertinents | {len(a_verifier)} à vérifier | {len(non_pertinents)} rejetés")


def synchroniser_excel():
    script=ROOT/"src"/"synchroniser_excel.py"
    if not script.exists(): return False
    try: return subprocess.run([sys.executable,str(script)],cwd=str(ROOT),check=False).returncode==0
    except Exception: return False


def envoyer_teams_simple(pertinents,a_verifier):
    try:
        stats=[]
        card=construire_resume_teams(
            {"nouveaux_pertinents":pertinents,"promus_pertinents":[],"nouveaux_a_verifier_2027":a_verifier,"evolutions_utiles":0},
            stats,
            {"date":datetime.now().strftime("%d/%m/%Y"),"pertinents":len(pertinents),"a_verifier":len(a_verifier),"taches_terminees":0,"taches_total":0,"taches_erreurs":0,"ia_analysees":LAST_IA_STATS.get("appels_38",0)+LAST_IA_STATS.get("appels_31",0),"ia_memoire":0,"ia_non_analyse":0,"quota_bloque":"NON","gemini_model":"3.8 + 3.1","gemini_score_min":0,"gemini_max_analyses":MAX_IA_38},None)
        sauvegarder_payload(card,OUTPUT/"teams_payload.json")
        res=envoyer_teams(card,DATA/"teams_last_sent.txt")
        (OUTPUT/"teams_result.json").write_text(json.dumps(res,ensure_ascii=False,indent=2),encoding="utf-8")
    except Exception as e: print(f"⚠️ Teams ignoré : {type(e).__name__}: {e}")


def main():
    debut=time.time()
    print("========================================")
    print("VEILLE APEC — PIPELINE PROPRE v1")
    print("========================================")
    print("2027 uniquement | géographie stricte | 3.8 analyste | 3.1 arbitre")
    departements=load_yaml("departements.yml")
    requetes=construire_requetes(departements)
    rss,err=collecter(requetes)
    print(f"RSS brut : {len(rss)}")

    zone={}
    try:
        for code,nom in NOMS_DEPARTEMENTS.items(): zone[nom]=code
        # Les sources externes peuvent apporter leurs propres lieux ; elles
        # restent ensuite soumises au même filtre géographique.
        externes=collecter_sources_externes(
            load_yaml("sources.yml",True), load_yaml("sources_collecte.yml",True),
            departements.get("departements",{}), [ANNEE_CIBLE], get_session, TIMEOUT, max_workers=6, zone=zone)
    except Exception as e:
        print(f"⚠️ Sources externes indisponibles : {type(e).__name__}: {e}"); externes=[]

    brut=rss+externes
    print(f"Brut total : {len(brut)}")
    decoder_google_news(brut)
    brut=dedoublonner(brut)
    print(f"Après dédoublonnage : {len(brut)}")

    # Enrichissement parallèle : page réelle avant le filtre géographique final.
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures=[ex.submit(enrichir,r) for r in brut]
        enrichis=[]
        for i,f in enumerate(as_completed(futures),1):
            try: enrichis.append(f.result())
            except Exception: pass
    candidats,rejets=qualifier(enrichis)
    print(f"Qualification : {len(candidats)} conservés | {len(rejets)} rejetés")

    analyses=appliquer_ia(candidats)
    analysed_ids={r.get("event_id") for r in analyses}
    # Tout candidat qualifié mais non envoyé à l'IA reste A_VERIFIER : il ne doit
    # pas disparaître silencieusement du CSV.
    for r in candidats:
        if r.get("event_id") not in analysed_ids:
            r["decision_ia"]="A_VERIFIER"; r["confiance_ia"]=0; r["raison_ia"]="Candidat qualifié mais hors TOP Gemini 3.8."; r["ia_analyse"]="NON"
    alluse=analyses+[r for r in candidats if r.get("event_id") not in analysed_ids]
    pertinents=[r for r in alluse if r.get("decision_ia")=="PERTINENT"]
    a_verifier=[r for r in alluse if r.get("decision_ia")=="A_VERIFIER"]
    non=[r for r in alluse if r.get("decision_ia")=="NON_PERTINENT"]
    # Les rejets déterministes sont conservés dans audit_rejets mais ne polluent
    # pas resultats_ia.csv.
    for r,reason in rejets: r["motif_rejet"]=reason

    sauvegarder(pertinents,a_verifier,non,brut)
    synchroniser_excel()
    envoyer_teams_simple(pertinents,a_verifier)
    print(f"Durée totale : {time.time()-debut:.1f}s")


if __name__ == "__main__":
    main()
