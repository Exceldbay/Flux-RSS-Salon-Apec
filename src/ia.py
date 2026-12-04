import os
import os
import json
import re
import unicodedata
from google import genai
from google.genai import errors as genai_errors, types
import time
import html as html_lib
from pathlib import Path
from urllib.request import Request, urlopen


# ============================================================
# CHRONOMETRE D'EXECUTION — VISIBILITE TEMPORELLE
# ============================================================
_CHRONO_DEBUT = time.perf_counter()

def temps_ecoule():
    """Retourne le temps écoulé depuis le chargement du script (HH:MM:SS.mmm)."""
    secondes = max(0.0, time.perf_counter() - _CHRONO_DEBUT)
    heures, reste = divmod(secondes, 3600)
    minutes, secondes = divmod(reste, 60)
    return f"{int(heures):02d}:{int(minutes):02d}:{secondes:06.3f}"

def log_temps(message):
    """Affiche un message horodaté avec le temps écoulé depuis le début."""
    maintenant = datetime.now().strftime("%H:%M:%S")
    print(f"⏱️ [{maintenant} | +{temps_ecoule()}] {message}", flush=True)

MODEL_35 = os.getenv("GEMINI_MODEL_35", os.getenv("GEMINI_MODEL_31", "gemini-3.5-flash-lite"))
MODEL_38 = os.getenv("GEMINI_MODEL_38", "gemini-3.8-flash")
# Alias de compatibilité : le code historique appelait encore ce modèle MODEL_31.
MODEL_31 = MODEL_35
MODEL = MODEL_35
IA_PATCH_VERSION = "2026-12-04-v68-fallback-35-si-38-indisponible"

# Sécurité réseau :
# - aucune requête Gemini ne doit pouvoir bloquer indéfiniment le workflow ;
# - le 3.8 est l’analyste principal ; le 3.5 Flash-Lite est réservé à l’arbitrage final ;
# - si le 3.8 dépasse son délai, l’analyse précédente est conservée.
GEMINI_TIMEOUT_31_MS = int(os.getenv("GEMINI_TIMEOUT_31_MS", "90000"))
GEMINI_TIMEOUT_38_MS = int(os.getenv("GEMINI_TIMEOUT_38_MS", "90000"))

# ============================================================
# PRÉ-ANALYSE GÉOGRAPHIQUE IA — SANS APPEL GEMINI
# ============================================================
# Cette étape appartient à la couche IA mais reste locale et gratuite.
# Elle intervient avant les 3 tours Gemini afin d'éviter de consommer
# des appels sur des événements manifestement hors périmètre.

DEPARTEMENTS_CIBLES = {"16", "17", "19", "23", "79", "86", "87"}
DEPARTEMENTS_NOMS = {
    "01":"ain","02":"aisne","03":"allier","04":"alpes-de-haute-provence","05":"hautes-alpes",
    "06":"alpes-maritimes","07":"ardeche","08":"ardennes","09":"ariege","10":"aube","11":"aude",
    "12":"aveyron","13":"bouches-du-rhone","14":"calvados","15":"cantal","16":"charente",
    "17":"charente-maritime","18":"cher","19":"correze","23":"creuse","24":"dordogne",
    "25":"doubs","26":"drome","27":"eure","28":"eure-et-loir","29":"finistere",
    "30":"gard","31":"haute-garonne","32":"gers","33":"gironde","34":"herault",
    "35":"ille-et-vilaine","36":"indre","37":"indre-et-loire","38":"isere","39":"jura",
    "40":"landes","41":"loir-et-cher","42":"loire","43":"haute-loire","44":"loire-atlantique",
    "45":"loiret","46":"lot","47":"lot-et-garonne","48":"lozere","49":"maine-et-loire",
    "50":"manche","51":"marne","52":"haute-marne","53":"mayenne","54":"meurthe-et-moselle",
    "55":"meuse","56":"morbihan","57":"moselle","58":"nievre","59":"nord","60":"oise",
    "61":"orne","62":"pas-de-calais","63":"puy-de-dome","64":"pyrenees-atlantiques",
    "65":"hautes-pyrenees","66":"pyrenees-orientales","67":"bas-rhin","68":"haut-rhin","69":"rhone",
    "70":"haute-saone","71":"saone-et-loire","72":"sarthe","73":"savoie","74":"haute-savoie",
    "75":"paris","76":"seine-maritime","77":"seine-et-marne","78":"yvelines","79":"deux-sevres",
    "80":"somme","81":"tarn","82":"tarn-et-garonne","83":"var","84":"vaucluse","85":"vendee",
    "86":"vienne","87":"haute-vienne","88":"vosges","89":"yonne","90":"territoire de belfort",
    "91":"essonne","92":"hauts-de-seine","93":"seine-saint-denis","94":"val-de-marne","95":"val-d-oise",
}

# Grandes villes hors périmètre utiles pour les cas où seul le nom de ville
# est présent sans département/code postal. Cette liste ne sert jamais à
# exclure une ville mentionnée uniquement comme origine du public.
VILLES_HORS_CIBLE = {
    # Hors des départements 16, 17, 19, 23, 79, 86, 87.
    # IMPORTANT : ne pas mettre ici Poitiers, Châtellerault, Limoges,
    # La Rochelle, Angoulême, Niort, Brive, Guéret, etc. : elles sont
    # précisément dans le périmètre de veille.
    "bordeaux","tours","paris","nice","agen",
    "nantes","angers","toulouse","montpellier","lille","rennes","nîmes","nimes",
    "orléans","orleans","clermont-ferrand","clermont ferrand","dijon","grenoble",
    "lyon","marseille","strasbourg","mulhouse","metz","nancy","rouen","caen",
    "amiens","le mans","le havre","saint-nazaire","mont-de-marsan","pau","bayonne",
    "périgueux","perigueux","bergerac","libourne","langon","chambéry","chambery",
    "saint-malo","colmar","alès","ales","montauban","avignon","troyes","reims",
}

DEPARTEMENTS_CIBLES_NOMS = {DEPARTEMENTS_NOMS[c] for c in DEPARTEMENTS_CIBLES}

def _geo_norm(value):
    value = unicodedata.normalize("NFKD", str(value or "").lower())
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = re.sub(r"[^a-z0-9\s-]", " ", value)
    return re.sub(r"\s+", " ", value).strip()

def _contient_mot(texte, mot):
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(mot) + r"(?![a-z0-9])", texte))

def preanalyser_geographie(resultat):
    """Pré-analyse géographique avant Gemini.

    Priorité aux champs qui décrivent le LIEU DE L'ÉVÉNEMENT. Une mention
    d'une autre ville dans le public, l'organisateur ou le contenu général
    ne suffit pas à exclure l'événement.

    Retourne un dictionnaire avec décision, zones détectées et niveau de
    confiance. Décision : GEO_CIBLE_CONFIRMEE / GEO_HORS_CIBLE /
    GEO_AMBIGUE / GEO_INCONNUE.
    """
    champs_lieu = [
        resultat.get("lieu_page", ""),
        resultat.get("lieu", ""),
        resultat.get("adresse_page", ""),
    ]
    champs_evenement = [
        resultat.get("titre_page", ""),
        resultat.get("titre", ""),
        resultat.get("description_page", ""),
        resultat.get("description", ""),
    ]
    lieu = _geo_norm(" ".join(str(x or "") for x in champs_lieu))
    evenement = _geo_norm(" ".join(str(x or "") for x in champs_evenement))
    texte_cible = lieu if lieu else evenement

    zones = []
    codes = []
    villes = []
    hors = []

    # 1. Code postal dans un champ de lieu : preuve très forte.
    for cp in re.findall(r"(?<!\d)(?:0[1-9]|[1-8]\d|9[0-5])\d{3}(?!\d)", lieu):
        code = cp[:2]
        codes.append(code)
        if code in DEPARTEMENTS_CIBLES:
            zones.append(f"{cp} ({DEPARTEMENTS_NOMS.get(code, code)})")
        else:
            hors.append(f"{cp} ({DEPARTEMENTS_NOMS.get(code, code)})")

    # 2. Nom de département dans le lieu.
    for code, nom in DEPARTEMENTS_NOMS.items():
        nom_n = _geo_norm(nom)
        if nom_n and _contient_mot(texte_cible, nom_n):
            codes.append(code)
            zones.append(f"{nom} ({code})") if code in DEPARTEMENTS_CIBLES else hors.append(f"{nom} ({code})")

    # 3. Ville hors cible uniquement lorsqu'elle est utilisée comme lieu.
    for ville in VILLES_HORS_CIBLE:
        if _contient_mot(texte_cible, _geo_norm(ville)):
            villes.append(ville)
            hors.append(ville)

    # 4. Indices de lieu dans le titre/texte : « à Bordeaux », « Bordeaux - »,
    # « Bordeaux, 33000 », etc. On reste volontairement prudent.
    for ville in VILLES_HORS_CIBLE:
        vn = _geo_norm(ville)
        if re.search(r"(?:\ba\s+|\bà\s+|[-–|/]\s*|,\s*)" + re.escape(vn) + r"(?:\s*[,|/-]|\s+\d{5}|$)", evenement):
            if ville not in hors:
                hors.append(ville)
            if ville not in villes:
                villes.append(ville)

    # Nettoyage des doublons.
    codes = sorted(set(codes))
    zones = list(dict.fromkeys(zones))
    villes = list(dict.fromkeys(villes))
    hors = list(dict.fromkeys(hors))

    # Une preuve hors cible dans le champ lieu prime immédiatement.
    if hors and (lieu or any(re.search(r"(?:\ba\s+|\bà\s+|[-–|/]\s*|,\s*)" + re.escape(_geo_norm(v)) + r"(?:\s*[,|/-]|\s+\d{5}|$)", evenement) for v in villes)):
        return {
            "geo_preanalyse": "GEO_HORS_CIBLE",
            "geo_confiance": 100,
            "geo_zones_detectees": "; ".join(zones),
            "geo_departements_detectes": "; ".join(codes),
            "geo_villes_detectees": "; ".join(villes),
            "geo_hors_cible": "; ".join(hors),
            "geo_motif": "Lieu d'événement explicitement hors des 7 départements cibles.",
        }

    if codes and any(c in DEPARTEMENTS_CIBLES for c in codes):
        return {
            "geo_preanalyse": "GEO_CIBLE_CONFIRMEE",
            "geo_confiance": 95,
            "geo_zones_detectees": "; ".join(zones),
            "geo_departements_detectes": "; ".join(codes),
            "geo_villes_detectees": "; ".join(villes),
            "geo_hors_cible": "; ".join(hors),
            "geo_motif": "Lieu explicitement rattaché à un département cible.",
        }

    dept_requete = str(resultat.get("departement", "")).strip()
    if dept_requete in DEPARTEMENTS_CIBLES:
        return {
            "geo_preanalyse": "GEO_AMBIGUE",
            "geo_confiance": 55,
            "geo_zones_detectees": "; ".join(zones),
            "geo_departements_detectes": "; ".join(codes),
            "geo_villes_detectees": "; ".join(villes),
            "geo_hors_cible": "; ".join(hors),
            "geo_motif": f"Le département de recherche est cible ({dept_requete}) mais le lieu précis n'est pas confirmé.",
        }

    return {
        "geo_preanalyse": "GEO_INCONNUE",
        "geo_confiance": 0,
        "geo_zones_detectees": "; ".join(zones),
        "geo_departements_detectes": "; ".join(codes),
        "geo_villes_detectees": "; ".join(villes),
        "geo_hors_cible": "; ".join(hors),
        "geo_motif": "Aucun lieu exploitable identifié.",
    }


# V54.1 — référentiel Apec : source officielle + secours local.
# Source de référence : https://www.apec.fr/tous-nos-metiers.html
# L'Apec présente les fiches métiers cadres par fonctions et décrit pour chaque
# fiche les activités, profils, compétences, diplômes et évolutions.
APEC_METIERS_URL = "https://www.apec.fr/tous-nos-metiers.html?t=all"
APEC_METIERS_CACHE = Path(os.getenv("APEC_METIERS_CACHE", "data/apec_metiers_referentiel.json"))
APEC_FICHES_INDEX_CACHE = Path(os.getenv("APEC_FICHES_INDEX_CACHE", "data/apec_fiches_index.json"))
APEC_FICHES_CONTEXT_CACHE = Path(os.getenv("APEC_FICHES_CONTEXT_CACHE", "data/apec_fiches_context.json"))
APEC_FICHES_MAX_PAR_CANDIDAT = int(os.getenv("APEC_FICHES_MAX_PAR_CANDIDAT", "3"))

# Secours local : sous-ensemble large de métiers connus, complété dynamiquement
# depuis la page officielle Apec. Le référentiel dynamique est la source de vérité.
METIERS_APEC_REFERENTIEL = {
"Acheteur","Acheteur industriel","Acheteur projets","Acheteur public","Approvisionneur","Assistant RH","Assistant achats","Assistant commercial","Assistant de direction","Assistant juridique","Auditeur externe","Auditeur interne","Avocat","BIM manager","Brand manager","Business analyst","Business developer","Business manager","Cadre de santé","Cadre supérieur de santé","Category manager","Chargé d'affaires","Chargé d'affaires dans l'industrie","Chargé d'appels d'offres","Chargé d'intelligence économique","Chargé d'études marketing","Chargé de communication","Chargé de conformité","Chargé de formation","Chargé de recrutement","Chargé de relation client","Chargé de la qualité","Chargé de mission commerciale","Chef de chantier","Chef des ventes","Commercial","Commercial export","Comptable","Conducteur d'opérations","Conducteur de travaux","Conseiller en gestion de patrimoine","Conseiller en évolution professionnelle","Consultant en organisation","Consultant en recrutement","Consultant finance","Consultant logistique","Consultant SIRH","Contract manager","Contrôleur de gestion","Data Engineer","Data analyst","Data scientist","Directeur administratif et financier","Directeur commercial","Directeur commercial et marketing","Directeur comptable","Directeur de centre de profit","Directeur de la communication","Directeur de la relation clients","Directeur de la supply chain","Directeur des achats","Directeur des ressources humaines","Directeur des systèmes d'information","Directeur du développement commercial","Directeur général","Directeur marketing","Directeur de production industrielle","Directeur de projets informatiques","Développeur","Développeur foncier","Economiste de la construction","Expert comptable","Fiscaliste","Formateur","Gestionnaire administration des ventes","Gestionnaire CRM","Gestionnaire de paie","Gestionnaire de la supply chain","Gestionnaire de flux logistiques","Généraliste RH","Ingénieur agroalimentaire","Ingénieur amélioration continue","Ingénieur avant-vente","Ingénieur calcul et structure","Ingénieur chimiste","Ingénieur d'affaires en informatique","Ingénieur d'affaires en ingénierie","Ingénieur d'études BTP","Ingénieur d'études environnement","Ingénieur de maintenance informatique","Ingénieur de production industrielle","Ingénieur de production informatique","Ingénieur en biotechnologies","Ingénieur en efficacité énergétique","Ingénieur en maintenance industrielle","Ingénieur en études et développement informatiques","Ingénieur génie civil","Ingénieur génie électrique","Ingénieur généraliste","Ingénieur industrialisation","Ingénieur R&D","Manager commercial","Merchandiser","Métrologue","Notaire","Pharmacien","Planneur stratégique","Pricing analyst","Project management officer","Responsable HSE","Responsable MOA","Responsable R&D","Responsable RH","Responsable RSE","Responsable SIRH","Responsable administratif et financier","Responsable administration du personnel","Responsable commercial","Responsable commercial régional","Responsable comptable","Responsable de bureau d'études","Responsable de formation","Responsable de la gestion des carrières","Responsable de la relation clients","Responsable de production industrielle","Responsable des achats","Responsable du contrôle de gestion","Responsable du recrutement","Responsable informatique","Responsable juridique","Responsable logistique","Responsable maintenance","Responsable maintenance industrielle","Responsable marketing","Responsable marketing digital","Responsable méthodes et industrialisation","Responsable qualité","Responsable rémunérations","Responsable sécurité informatique","Responsable services généraux","Responsable trésorerie","Retail manager","Risk manager","Social media manager","Statisticien","Supply planner","Technico-commercial","Traffic manager","Trésorier d'entreprise","UX designer","Urbaniste","Web analyst","Web designer","Webmaster","Yield manager","Actuaire","Analyste financier","Analyste SOC","Administrateur réseaux","Administrateur système","Architecte réseaux","Architecte système","Architecte infrastructures","Chief data officer","Consultant PLM","Consultant Qualité","Consultant technique progiciel","Directeur QHSE","Directeur technique de production industrielle","Responsable ordonnancement et planification","Responsable gestion des stocks","Responsable préparation - réception - expédition","Responsable support technique","Responsable service après-vente","Responsable d'exploitation transport","Affréteur","Agent de transport","Déclarant en douane","Infirmier coordinateur","Psychologue du travail","Responsable de magasin","Chef de caisses"
}

def _normaliser_metier_apec(v):
    return unicodedata.normalize("NFKD", str(v or "").lower()).encode("ascii", "ignore").decode("ascii").strip()

def _charger_json_cache(path, default):
    try:
        data=json.loads(path.read_text(encoding="utf-8"))
        return data
    except Exception:
        return default

def _sauver_json_cache(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

def charger_referentiel_apec():
    """Charge les intitulés depuis la page officielle Apec.

    La page Apec expose actuellement les fiches métiers cadres avec leurs liens.
    On récupère les intitulés exacts et les URLs des fiches ; le cache permet de
    continuer sans réseau lors des exécutions suivantes.
    """
    metiers=set(METIERS_APEC_REFERENTIEL)
    index={}
    try:
        req=Request(APEC_METIERS_URL,headers={"User-Agent":"Mozilla/5.0 (compatible; Flux-RSS-Salon-Apec/54.2)"})
        html=urlopen(req,timeout=20).read().decode("utf-8","ignore")
        # Intitulés exacts + URL de fiche, ex. « Acheteur F/H ».
        for href,label in re.findall(r'<a[^>]+href=["\\\']([^"\\\']+)["\\\'][^>]*>(.*?)</a>',html,flags=re.I|re.S):
            texte=re.sub(r"<[^>]+>"," ",label)
            texte=html_lib.unescape(re.sub(r"\s+"," ",texte)).strip()
            m=re.match(r"^(.*?)\s+F/H$",texte,re.I)
            if not m:
                continue
            nom=re.sub(r"\s+"," ",m.group(1)).strip(" -–—")
            if not (2 <= len(nom) <= 120):
                continue
            url=href
            if url.startswith("/"):
                url="https://www.apec.fr"+url
            elif not url.startswith("http"):
                url="https://www.apec.fr/"+url.lstrip("/")
            metiers.add(nom)
            index[nom]=url
        if len(metiers)>=300:
            _sauver_json_cache(APEC_METIERS_CACHE,sorted(metiers))
        if len(index)>=300:
            _sauver_json_cache(APEC_FICHES_INDEX_CACHE,index)
    except Exception:
        cached=_charger_json_cache(APEC_METIERS_CACHE,[])
        if isinstance(cached,list):
            metiers.update(str(x) for x in cached if x)
        cached_index=_charger_json_cache(APEC_FICHES_INDEX_CACHE,{})
        if isinstance(cached_index,dict):
            index.update({str(k):str(v) for k,v in cached_index.items() if k and v})
    return sorted(metiers), index

METIERS_APEC_REFERENTIEL, APEC_FICHES_INDEX = charger_referentiel_apec()
METIERS_APEC_REFERENTIEL=set(METIERS_APEC_REFERENTIEL)
METIERS_APEC_NORMALISES={_normaliser_metier_apec(m):m for m in METIERS_APEC_REFERENTIEL}

def _metiers_apec_detectes(texte):
    n=_normaliser_metier_apec(texte)
    return sorted({lib for norm,lib in METIERS_APEC_NORMALISES.items() if norm and re.search(r"(?<![a-z0-9])"+re.escape(norm)+r"(?![a-z0-9])",n)})

def charger_fiches_apec_pour_metiers(metiers):
    """Récupère, seulement pour les métiers détectés, un extrait des fiches Apec.

    Les fiches sont stockées en cache afin de ne pas re-télécharger les mêmes
    pages à chaque run. L'extrait sert de preuve documentaire au raisonnement
    Gemini ; il ne crée jamais de métier absent du référentiel Apec.
    """
    cache=_charger_json_cache(APEC_FICHES_CONTEXT_CACHE,{})
    if not isinstance(cache,dict): cache={}
    sorties=[]
    for metier in list(dict.fromkeys(metiers))[:APEC_FICHES_MAX_PAR_CANDIDAT]:
        url=APEC_FICHES_INDEX.get(metier)
        if not url:
            # tolérance aux variantes d'accents/casse
            nm=_normaliser_metier_apec(metier)
            url=next((u for k,u in APEC_FICHES_INDEX.items() if _normaliser_metier_apec(k)==nm),None)
        if not url:
            continue
        cle=url
        if cle in cache and cache[cle].get("texte"):
            sorties.append(cache[cle]); continue
        try:
            req=Request(url,headers={"User-Agent":"Mozilla/5.0 (compatible; Flux-RSS-Salon-Apec/54.2)"})
            raw=urlopen(req,timeout=15).read().decode("utf-8","ignore")
            texte=re.sub(r"<script.*?</script>|<style.*?</style>"," ",raw,flags=re.I|re.S)
            texte=html_lib.unescape(re.sub(r"<[^>]+>"," ",texte))
            texte=re.sub(r"\s+"," ",texte).strip()
            # Conserver le début + les zones structurantes de la fiche.
            morceaux=[]
            for motif in ("Missions et activités","Formation et expérience","Savoir-faire et compétences","Évolutions possibles"):
                pos=texte.lower().find(motif.lower())
                if pos>=0:
                    morceaux.append(texte[pos:pos+1300])
            extrait=" ".join(morceaux)[:4200] if morceaux else texte[:2500]
            item={"metier":metier,"url":url,"texte":extrait,"date_cache":time.strftime("%Y-%m-%d")}
            cache[cle]=item; sorties.append(item)
        except Exception:
            continue
    _sauver_json_cache(APEC_FICHES_CONTEXT_CACHE,cache)
    return sorties

def analyser_pertinence_apec_v54(resultat):
    """Calcule une pertinence Apec documentée avant Gemini.

    La preuve métier vient uniquement du référentiel Apec ; la pertinence finale
    combine cette preuve avec le public, la mission et, si disponible, la fiche
    métier Apec correspondante et les données OpenAgenda.
    """
    metiers=_metiers_apec_detectes(" ".join(str(resultat.get(k,"")) for k in ("titre","description","titre_page","description_page","extrait_page")))
    fiches=charger_fiches_apec_pour_metiers(metiers)
    resultat["metiers_apec_detectes_v54"]=metiers
    resultat["fiches_metiers_apec_v54"]=[{"metier":x.get("metier"),"url":x.get("url")} for x in fiches]
    # Contexte des fiches Apec réellement récupérées : il est transmis à Gemini.
    # Le modèle ne doit pas seulement voir le nom du métier, mais les éléments
    # Apec servant à vérifier la proximité : missions, activités, profils,
    # compétences et évolutions.
    resultat["fiches_apec_context_v54"]=[
        {
            "metier":x.get("metier",""),
            "url":x.get("url",""),
            "texte":str(x.get("texte", ""))[:7000],
        }
        for x in fiches
    ]
    resultat["preuve_fiches_apec_v54"]="OUI" if fiches else "NON"
    texte_titre=_normaliser_metier_apec(" ".join(str(resultat.get(k,"")) for k in ("titre","titre_page")))
    titre_detectes=[m for m in metiers if re.search(r"(?<![a-z0-9])"+re.escape(_normaliser_metier_apec(m))+r"(?![a-z0-9])",texte_titre)]
    resultat["metiers_apec_titre_v54"]=titre_detectes
    resultat["metier_apec_v54"]="OUI" if metiers else "NON"
    resultat["metier_apec_fort_v54"]="OUI" if titre_detectes else "NON"
    public=len(resultat.get("apec_publics_detectes_v43",[]))
    mission=len(resultat.get("apec_missions_detectees_v43",[]))
    score=0; raisons=[]
    if titre_detectes: score+=45; raisons.append("métier cadre Apec dans le titre")
    elif metiers: score+=25; raisons.append("métier cadre Apec dans le contenu")
    if fiches: score+=10; raisons.append("fiche métier Apec officielle récupérée")
    if public: score+=min(20,10*public); raisons.append("public compatible Apec")
    if mission: score+=min(20,10*mission); raisons.append("mission Apec détectée")
    if resultat.get("openagenda_v54")=="OUI": score+=min(10,int(resultat.get("openagenda_preuve_v54",0) or 0)//10); raisons.append("preuve OpenAgenda")
    resultat["pertinence_apec_v54"]=min(100,score)
    resultat["raison_pertinence_apec_v54"]="; ".join(raisons) if raisons else "Aucune preuve Apec suffisamment explicite"
    return resultat

def _appel_modele(client, modele, prompt):
    """Appel Gemini avec délai maximal explicite.

    Le workflow ne doit jamais rester bloqué sur generate_content().
    Le 3.8 reçoit en plus un thinking_level LOW pour limiter les latences
    observées sur ce modèle.
    """
    debut = time.time()

    if modele == MODEL_38:
        timeout_ms = GEMINI_TIMEOUT_38_MS
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            thinking_config=types.ThinkingConfig(thinking_level="LOW"),
            http_options=types.HttpOptions(timeout=timeout_ms),
        )
    else:
        timeout_ms = GEMINI_TIMEOUT_31_MS
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    try:
        response = client.models.generate_content(
            model=modele,
            contents=prompt,
            config=config,
        )
    except Exception as exc:
        duree = round(time.time() - debut, 1)
        raise RuntimeError(
            f"{type(exc).__name__} après {duree}s "
            f"(timeout configuré={timeout_ms} ms) : {str(exc)[:700]}"
        ) from exc

    texte = (response.text or "").strip()
    if not texte:
        raise RuntimeError(
            f"Réponse Gemini vide après {round(time.time() - debut, 1)}s "
            f"(modèle={modele})"
        )

    if texte.startswith("```"):
        texte = texte.replace("```json", "").replace("```", "").strip()

    try:
        return json.loads(texte)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"JSON Gemini invalide après {round(time.time() - debut, 1)}s : "
            f"{texte[:500]}"
        ) from exc


def _normaliser_decision(data):
    decision = str(data.get("decision", "A_VERIFIER")).strip().upper()
    if decision not in {"PERTINENT", "A_VERIFIER", "NON_PERTINENT"}:
        decision = "A_VERIFIER"
    try:
        confiance = int(data.get("confiance", 0))
    except (TypeError, ValueError):
        confiance = 0
    return decision, max(0, min(100, confiance))


def _type_erreur_ia(message):
    texte = str(message or "").upper()
    if "429" in texte or "RESOURCE_EXHAUSTED" in texte or "QUOTA" in texte:
        return "HTTP_429_QUOTA"
    if "503" in texte or "UNAVAILABLE" in texte:
        return "HTTP_503_UNAVAILABLE"
    if "TIMEOUT" in texte or "DEADLINE" in texte:
        return "TIMEOUT"
    if "JSON" in texte:
        return "JSON_INVALIDE"
    return "AUTRE"

def _base_indisponible(message, modele=MODEL_31):
    return {
        "decision_ia":"IA_INDISPONIBLE",
        "confiance_ia":0,
        "raison_ia":message,
        "modele_ia":modele,
        "erreur_ia_type":_type_erreur_ia(message),
    }


def _contexte(resultat):
    return f"""
DONNÉES DE L'ÉVÉNEMENT
Titre : {resultat.get('titre','')}
Description : {resultat.get('description','')}
Source : {resultat.get('source','')}
URL : {resultat.get('url','')}
Département : {resultat.get('departement','')}
Année de référence : 2027 uniquement
Année recherchée : {resultat.get('annee_recherchee','')}
Année détectée : {resultat.get('annee_detectee','')}
RÈGLE ABSOLUE : seule l’édition 2027 doit être analysée ou restituée. Les éditions 2026 et antérieures sont ignorées.
Événement détecté : {resultat.get('evenement_detecte','')}
Géographie vérifiée : {resultat.get('geographie_verifiee','')}
Score Python : {resultat.get('score_cible_apec', resultat.get('score',0))}
Signaux cible : {resultat.get('signaux_cible_apec','')}
Signaux supérieur : {resultat.get('signaux_superieur','')}
Signaux entreprises : {resultat.get('signaux_entreprise','')}
Signaux exclusion : {resultat.get('signaux_exclusion','')}
Titre page : {resultat.get('titre_page','')}
Description page : {resultat.get('description_page','')}
Date événement page : {resultat.get('date_evenement_page','')}
Lieu page : {resultat.get('lieu_page','')}
Organisateur page : {resultat.get('organisateur_page','')}
Preuve cible : {resultat.get('preuve_cible','')}
Public détecté : {resultat.get('public_cible','')}
Type événement : {resultat.get('type_evenement','')}
Métiers Apec détectés : {resultat.get('metiers_apec_detectes_v54','')}
Pertinence Apec calculée : {resultat.get('pertinence_apec_v54',0)}/100
Preuve fiche(s) métier Apec : {resultat.get('preuve_fiches_apec_v54','NON')}
Fiches métiers Apec : {resultat.get('fiches_metiers_apec_v54','')}
OpenAgenda preuve : {resultat.get('openagenda_preuve_v54',0)}
"""



def _filtre_apec_api(resultat):
    """Cadre d'analyse Apec transmis directement à Gemini.

    La décision repose d'abord sur les 3 missions principales de l'Apec.
    Les fiches métiers sont seulement une preuve complémentaire lorsqu'un
    métier précis apparaît ; elles ne sont jamais obligatoires.
    """
    metiers = resultat.get("metiers_apec_detectes_v54", []) or []
    titres = resultat.get("metiers_apec_titre_v54", []) or []
    publics = resultat.get("apec_publics_detectes_v43", []) or []
    missions = resultat.get("apec_missions_detectees_v43", []) or []
    exclusions = resultat.get("apec_exclusions_detectees_v43", []) or []
    oa = resultat.get("openagenda_v54") == "OUI"

    return f"""
================ CADRE D'ANALYSE APEC — OBLIGATOIRE ================
Tu ne dois PAS chercher à faire correspondre artificiellement l'événement à une
fiche métier Apec. Le critère principal est la correspondance avec les missions
réelles de l'Apec. Une fiche métier peut seulement renforcer une conclusion lorsqu'un
métier précis est effectivement concerné.

RÉFÉRENCE APEC — 3 MISSIONS PRINCIPALES
MISSION 1 — ÉVOLUTION PROFESSIONNELLE : accompagner les cadres et jeunes diplômés
dans leur parcours professionnel : premier emploi, recherche d'emploi, mobilité,
évolution, reconversion, développement des compétences et sécurisation du parcours.
MISSION 2 — RECRUTEMENT CADRE : aider les entreprises, notamment les TPE-PME, à
réussir leurs recrutements cadres : conseil et méthodes de recrutement, mise en
relation offres/profils, attractivité employeur, rencontre avec des talents et
accompagnement autour du recrutement.
MISSION 3 — ÉCLAIRAGE DU MARCHÉ : produire et partager des données, études,
analyses et clés de compréhension sur l'emploi cadre, les compétences, les
métiers, les territoires et les mutations du travail afin d'éclairer les acteurs.

L'Apec accompagne notamment les cadres et jeunes diplômés à partir de Bac+3 et les
entreprises ayant des besoins en compétences cadres. Un événement n'est donc pas
pertinent simplement parce qu'il contient les mots « emploi », « étudiant »,
« entreprise », « recrutement », « carrière » ou « forum ».

SIGNALS DÉTECTÉS
Métiers Apec : {metiers}
Métiers dans le titre : {titres}
Publics Apec : {publics}
Missions détectées : {missions}
Exclusions détectées : {exclusions}
OpenAgenda : {oa}

RÈGLES DE COMPARAISON
1. Décris d'abord ce que l'événement fait réellement, sans interprétation.
2. Identifie ensuite les publics, objectifs, acteurs et modalités réellement prouvés.
3. Compare séparément l'événement aux 3 missions Apec :
   - Mission 1 : évolution professionnelle des cadres/jeunes diplômés
   - Mission 2 : recrutement cadre et relation entreprises/TPE-PME
   - Mission 3 : éclairage du marché de l'emploi cadre
4. Pour chaque mission, indique : FORTE / MOYENNE / FAIBLE / ABSENTE + une preuve.
5. PERTINENT exige au moins une correspondance FORTE ou plusieurs correspondances
   MOYENNES clairement démontrées, ainsi qu'une preuve événementielle concrète.
6. A_VERIFIER est obligatoire lorsque le rapprochement est plausible mais qu'une
   information essentielle manque (public, objectif, entreprises, recrutement,
   niveau d'études, date, lieu, etc.).
7. NON_PERTINENT lorsque l'événement est principalement hors champ : lycée,
   collège, job étudiant, orientation pré-bac, grand public sans cible cadre,
   formation sans débouché/relation cadre démontrée, événement purement culturel,
   sportif ou commercial, ou simple article sans événement identifiable.
8. Ne déduis jamais « cadre » à partir d'un secteur. Industrie ≠ ingénieurs par
   défaut ; université ≠ public cadre par défaut ; présence d'entreprises ≠ recrutement.
9. Une mention d'un métier Apec dans un programme de formation n'est pas une preuve
   de pertinence. Le métier ne devient utile que si l'événement porte réellement sur
   son recrutement, sa découverte professionnelle, sa mobilité ou son évolution.
10. OpenAgenda est une source de preuve de l'événement (date, lieu, organisateur,
    description, public), pas une preuve automatique de pertinence Apec.
11. Toute information relative à une édition 2026 ou antérieure est HISTORIQUE et
    DOIT ÊTRE IGNORÉE dans l'analyse et dans les champs de sortie. L'analyse porte
    exclusivement sur l'édition 2027. Ne cite jamais 2026 dans la sortie finale.

GATE APEC
- PASS : une mission Apec est concrètement démontrée et l'événement offre une
  vraie possibilité d'action/présence/intérêt pour l'Apec.
- VERIFY : lien plausible mais preuve incomplète.
- FAIL : aucun lien suffisamment démontré.

CHAMPS OBLIGATOIRES
- apec_gate = PASS | VERIFY | FAIL
- mission_apec_1_evolution = FORTE | MOYENNE | FAIBLE | ABSENTE
- mission_apec_2_recrutement = FORTE | MOYENNE | FAIBLE | ABSENTE
- mission_apec_3_eclairage = FORTE | MOYENNE | FAIBLE | ABSENTE
- mission_apec_correspondance = phrase courte expliquant les missions réellement concernées
- apec_metier_match = OUI | NON | INCONNU
- apec_fiche_match = FORT | MOYEN | FAIBLE | ABSENT | NON_NECESSAIRE
- apec_preuve = preuve factuelle courte
- apec_motif_filtre = explication du gate
====================================================================
"""


def _forcer_gate_apec_api(resultat, data):
    """Applique le gate Apec après la réponse API pour éviter un PERTINENT incohérent."""
    data = dict(data or {})
    gate = str(data.get("apec_gate", "")).upper().strip()
    metier = str(data.get("apec_metier_match", "")).upper().strip()
    fiche = str(data.get("apec_fiche_match", "")).upper().strip()
    mission = str(data.get("apec_mission_match", "")).upper().strip()
    raisons=[]

    # La présence d'un métier exact dans le référentiel local est une preuve
    # objective ; la décision finale doit cependant aussi regarder la mission.
    metiers = resultat.get("metiers_apec_detectes_v54", []) or []
    titres = resultat.get("metiers_apec_titre_v54", []) or []
    publics = resultat.get("apec_publics_detectes_v43", []) or []
    missions = resultat.get("apec_missions_detectees_v43", []) or []
    exclusions = resultat.get("apec_exclusions_detectees_v43", []) or []

    if exclusions:
        gate = "FAIL"
        raisons.append("exclusion Apec détectée")
    if gate == "PASS":
        if not (metier in {"OUI","YES"} or fiche in {"FORT","MOYEN"} or mission in {"FORTE","MOYENNE"}):
            gate = "VERIFY"
            raisons.append("aucune preuve Apec structurée suffisante")
        if not (metiers or titres or missions or publics):
            gate = "FAIL"
            raisons.append("aucun signal Apec exploitable")

    decision, confiance = _normaliser_decision(data)
    if gate == "FAIL":
        decision = "NON_PERTINENT"
        confiance = min(confiance, 95)
    elif gate == "VERIFY" and decision == "PERTINENT":
        decision = "A_VERIFIER"
        confiance = min(confiance, 74)
    elif gate == "PASS" and decision == "NON_PERTINENT":
        # Le gate ne force jamais un faux positif : une preuve Apec peut exister
        # mais l'événement rester non pertinent si son objet réel ne correspond pas.
        pass

    data["apec_gate"] = gate or "VERIFY"
    data["apec_metier_match"] = metier or ("OUI" if metiers else "NON")
    data["apec_fiche_match"] = fiche or ("MOYEN" if resultat.get("preuve_fiches_apec_v54") == "OUI" else "ABSENT")
    data["apec_mission_match"] = mission or ("FORTE" if missions else "ABSENTE")
    data["apec_preuve"] = data.get("apec_preuve") or resultat.get("raison_pertinence_apec_v54", "")
    data["apec_motif_filtre"] = data.get("apec_motif_filtre") or "; ".join(raisons) or resultat.get("raison_pertinence_apec_v54", "")
    data["decision_ia"] = decision
    data["confiance_ia"] = confiance
    data["raison_ia"] = data.get("raison") or data.get("raison_ia", "")
    return data

def _prompt_t1(resultat):
    return f"""
Tu es analyste de veille événementielle Apec. Tu dois reconstruire humainement l'événement avant de décider.
Cible : cadres, managers, experts, dirigeants, jeunes diplômés Bac+3/Bac+5+, étudiants de l'enseignement supérieur proches du diplôme, masters, IAE, universités, écoles d'ingénieurs/commerce, grandes écoles, doctorants/docteurs, alumni et relations entreprises/recruteurs pour ces publics.
Zone : 16,17,19,23,79,86,87. Priorité : 2027.
{_contexte(resultat)}

Réponds UNIQUEMENT en JSON. Analyse qui est réellement visé, ce qui prouve l'intérêt Apec et ce qui manque. Ne jamais inventer. Ignore toute information provenant d’une édition 2026 ou antérieure. La sortie doit décrire uniquement l’événement 2027.
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"",
 "resume_evenement":"résumé factuel de l'événement 2027 en 2 à 4 phrases",
 "informations_importantes":{{
   "date":"date 2027 ou INCONNUE",
   "lieu":"lieu précis ou INCONNU",
   "organisateur":"organisateur ou INCONNU",
   "public":"public réellement visé",
   "type":"type d'événement",
   "entreprises_recruteurs":"entreprises/recruteurs identifiés ou INCONNU",
   "modalites":"inscription, accès, participation ou INCONNU"
 }},
 "public_cible":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL",
 "preuve_cible":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "comparaison_apec":"comparaison structurée : événement vs mission 1, mission 2, mission 3",
 "ce_que_apec_fait":"services/actions Apec réellement mobilisables ici",
 "missions_apec_correspondantes":"liste des missions 1/2/3 réellement concernées",
 "niveau_correspondance_missions":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "ecarts_apec":"ce qui ne correspond pas au champ Apec",
 "opportunite_apec":"opportunité concrète pour l'Apec, ou AUCUNE",
 "preuve_decisive":"",
 "action_recommandee":"",
 "apec_gate":"PASS|VERIFY|FAIL",
 "apec_metier_match":"OUI|NON|INCONNU",
 "apec_fiche_match":"FORT|MOYEN|FAIBLE|ABSENT",
 "apec_mission_match":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_1_evolution":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_2_recrutement":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_3_eclairage":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_correspondance":"",
 "apec_preuve":"",
 "apec_motif_filtre":""
}}
"""


def _prompt_t2(resultat, t1):
    return f"""
Tu es le contre-expert d'une veille Apec. Tu dois essayer de démontrer que l'analyse T1 est erronée ou trop optimiste avant de confirmer quoi que ce soit.
Cherche particulièrement : public lycée/collège, grand public, job étudiant, événement généraliste, article éditorial, date passée, hors géographie, absence de preuve, contradiction entre sources, et confusion entre étudiants et étudiants du supérieur.
Une simple absence du mot « cadre » n'est pas une exclusion si le contexte prouve un public qualifié.
{_contexte(resultat)}

ANALYSE T1
{json.dumps(t1, ensure_ascii=False)}

Réponds UNIQUEMENT en JSON :
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"",
 "resume_evenement":"résumé corrigé si nécessaire, uniquement sur 2027",
 "contre_argument_principal":"",
 "contradictions":"",
 "comparaison_apec":"",
 "ecarts_apec":"",
 "preuve_cible":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "public_cible":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL"
}}
"""


def _prompt_t3(resultat, t1, t2):
    return f"""
{_filtre_apec_api(resultat)}

Tu es l'arbitre final Gemini 3.5 Flash-Lite d'une veille Apec. Tu dois TRANCHER, pas faire une moyenne.
Tu disposes de deux analyses contradictoires. Choisis la décision la mieux démontrée par les preuves. Si l'intérêt Apec est plausible mais insuffisamment prouvé, choisis A_VERIFIER. Pour PERTINENT, exige une preuve réelle du public ou de la relation entreprises/recrutement correspondant à la cible.
{_contexte(resultat)}

TOUR 1
{json.dumps(t1, ensure_ascii=False)}

TOUR 2 — CONTRE-ANALYSE
{json.dumps(t2, ensure_ascii=False)}

Réponds UNIQUEMENT en JSON :
{{
 "decision":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance":0,
 "raison":"décision finale courte et factuelle",
 "resume_evenement":"résumé final factuel de l'événement 2027",
 "informations_importantes":{{"date":"","lieu":"","organisateur":"","public":"","type":"","entreprises_recruteurs":"","modalites":""}},
 "comparaison_apec":"comparaison structurée avec les 3 missions Apec",
 "ce_que_apec_fait":"actions/services Apec réellement mobilisables",
 "missions_apec_correspondantes":"missions 1/2/3 concernées",
 "niveau_correspondance_missions":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "ecarts_apec":"écarts ou limites",
 "opportunite_apec":"opportunité éventuelle pour l'Apec",
 "preuve_decisive":"preuve qui justifie le choix",
 "contre_argument_principal":"principal élément qui pourrait faire douter",
 "public_final":"CADRES|JEUNES_DIPLOMES|BAC+5|BAC+3|ETUDIANTS_SUPERIEUR|GRAND_PUBLIC|LYCEENS|COLLEGIENS|JOB_ETUDIANT|INCONNU",
 "type_evenement_final":"RECRUTEMENT|CAREER|FORUM_ENTREPRISES|FORMATION_SUPERIEURE|ALUMNI|PORTES_OUVERTES_SUPERIEUR|JOB_DATING|SALON_EMPLOI|SALON_ETUDIANT|EVENEMENT_INDETERMINE|ARTICLE_EDITORIAL",
 "action_recommandee":""
}}
"""


def _appel31(prompt):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key:
        return _base_indisponible("Clé GEMINI_API_KEY absente.")
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_31, prompt)
        decision, confiance=_normaliser_decision(data)
        data.update({"decision_ia":decision,"confiance_ia":confiance,"raison_ia":data.get("raison", ""),"modele_ia":MODEL_31})
        return data
    except genai_errors.APIError as e:
        code = getattr(e, "code", "?")
        message = str(getattr(e, "message", str(e)))
        detail = message[:900]
        code_txt = str(code).upper()
        msg_txt = message.upper()
        if "429" in code_txt or "RESOURCE_EXHAUSTED" in msg_txt or "QUOTA" in msg_txt:
            err_type = "HTTP_429_QUOTA"
        elif "503" in code_txt or "UNAVAILABLE" in msg_txt:
            err_type = "HTTP_503_UNAVAILABLE"
        elif "504" in code_txt or "DEADLINE" in msg_txt:
            err_type = "HTTP_504_DEADLINE"
        else:
            err_type = "API_ERROR"
        return _base_indisponible(
            f"Gemini 3.5 Flash-Lite {err_type} | HTTP {code} | {type(e).__name__} | {detail}"
        )
    except Exception as e:
        detail = str(e)[:900]
        txt = f"{type(e).__name__} {detail}".upper()
        if "TIMEOUT" in txt or "TIMED OUT" in txt:
            err_type = "TIMEOUT"
        elif "503" in txt or "UNAVAILABLE" in txt:
            err_type = "HTTP_503_UNAVAILABLE"
        elif "504" in txt or "DEADLINE" in txt:
            err_type = "HTTP_504_DEADLINE"
        else:
            err_type = "AUTRE"
        return _base_indisponible(
            f"Gemini 3.5 Flash-Lite {err_type} | {type(e).__name__} | {detail}"
        )


def analyser_resultat_31(resultat):
    data = _forcer_gate_apec_api(resultat, _appel31(_prompt_t1(resultat)))
    data["decision_ia_1"] = data.get("decision_ia", "A_VERIFIER")
    data["confiance_ia_1"] = data.get("confiance_ia", 0)
    data["raison_ia_1"] = data.get("raison_ia", "")
    data["modele_ia_31_t1"] = MODEL_31
    return data


def analyser_resultat_31_tour2(resultat, t1):
    data = _forcer_gate_apec_api(resultat, _appel31(_prompt_t2(resultat, t1)))
    data["decision_ia_31_t2"] = data.get("decision_ia", "A_VERIFIER")
    data["confiance_ia_31_t2"] = data.get("confiance_ia", 0)
    data["raison_ia_31_t2"] = data.get("raison_ia", "")
    data["modele_ia_31_t2"] = MODEL_31
    return data


def analyser_resultat_31_tour3(resultat, t1, t2):
    data = _forcer_gate_apec_api(resultat, _appel31(_prompt_t3(resultat, t1, t2)))
    data["decision_ia_31_t3"] = data.get("decision_ia", "A_VERIFIER")
    data["confiance_ia_31_t3"] = data.get("confiance_ia", 0)
    data["raison_ia_31_t3"] = data.get("raison_ia", "")
    data["modele_ia_31_t3"] = MODEL_31
    return data


def _prompt_38(resultat, dossier):
    metiers = _metiers_apec_detectes(" ".join(str(resultat.get(k,"")) for k in ("titre","description","titre_page","description_page")))
    oa = "openagenda.com" in str(resultat.get("url","")).lower() or "openagenda" in str(resultat.get("source","")).lower()
    regles_v54 = _filtre_apec_api(resultat) + f"""

REGLE SENIOR 3.8 : tu es le dernier filtre Apec. Une décision PERTINENT est interdite si le gate Apec n'est pas PASS. Tu dois contrôler la correspondance entre l'événement réel et les missions/compétences/profils des fiches Apec fournies. Si la preuve est insuffisante, RETROGRADER vers A_VERIFIER. Si aucun lien métier/mission Apec crédible n'existe, REJETER. Métiers Apec détectés : {metiers}. OpenAgenda détecté : {oa}."""
    return f"""
{regles_v54}

Tu es le responsable senior de veille Apec. Tu reçois un dossier déjà analysé trois fois par Gemini 3.5 Flash-Lite. Tu dois comparer le dossier aux 3 missions principales de l’Apec avant toute décision. Les fiches métiers ne sont qu’un élément secondaire. Ton rôle est d'approfondir uniquement les dix meilleurs dossiers, de vérifier la solidité de la preuve et d'arbitrer.
Ne fabrique aucune information. Ne remplace pas mécaniquement le T3.

Ta sortie doit aussi fournir une fiche de synthèse exploitable : les informations importantes de l'événement 2027, puis une comparaison explicite avec le périmètre et les missions de l'Apec. Toute mention de 2026 doit être ignorée et ne doit pas apparaître dans les champs de sortie. Distingue clairement : 1) ce que l'événement est réellement, 2) ce que l'Apec fait, 3) ce qui correspond, 4) ce qui ne correspond pas, 5) la décision finale et sa preuve.

DOSSIER ÉVÉNEMENT
{_contexte(resultat)}

DOSSIER STRUCTURÉ 3.1
{json.dumps(dossier, ensure_ascii=False, indent=2)}

Décide : CONFIRMER si la décision T3 est solide ; RETROGRADER si elle est trop positive ou insuffisamment prouvée ; REJETER si elle est clairement fausse.
Retourne UNIQUEMENT :
{{
 "arbitrage":"CONFIRMER|RETROGRADER|REJETER",
 "decision_ia_38":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance_ia_38":0,
 "raison_ia_38":"",
 "analyse_humaine_38":"résumé de ce que l'événement est réellement et pourquoi il compte ou non pour l'Apec",
 "action_recommandee_38":"",
 "preuve_38":"preuve principale utilisée",
 "apec_gate":"PASS|VERIFY|FAIL",
 "apec_metier_match":"OUI|NON|INCONNU",
 "apec_fiche_match":"FORT|MOYEN|FAIBLE|ABSENT",
 "apec_mission_match":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_1_evolution":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_2_recrutement":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_3_eclairage":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_correspondance":"",
 "apec_preuve":"",
 "apec_motif_filtre":""
}}
"""



def _prompt_38_analyste(resultat):
    return f"""
Tu es l'ANALYSTE PRINCIPAL de la veille Apec.
Tu analyses UN événement réel et concret prévu en 2027.

OBJECTIF : déterminer si cet événement présente un intérêt réel pour l'Apec, sans exiger une correspondance exacte avec une fiche métier Apec.

CONTRÔLES DÉTERMINISTES : tu ne dois jamais inventer ou corriger la géographie ou la date. Si le dossier indique GEO_HORS_CIBLE, une date 2027 non confirmée ou un événement non démontré, signale-le dans les preuves et ne transforme pas une hypothèse en fait.

ÉVALUE INDÉPENDAMMENT les 3 missions :
1. évolution professionnelle des cadres et jeunes diplômés ;
2. recrutement de cadres ;
3. éclairage / animation du marché de l'emploi cadre.

RÈGLES ABSOLUES :
- Analyse uniquement l'édition 2027. Ignore les anciennes éditions.
- Ne fabrique aucune information.
- Une mention générique d'emploi, de recrutement ou d'entreprise ne suffit pas.
- Une correspondance exacte avec un métier Apec n'est PAS obligatoire.
- La décision doit reposer sur les preuves concernant le public, les entreprises, les recruteurs, le niveau d'études, le contenu et l'objectif réel de l'événement.
- Si les preuves sont insuffisantes mais qu'un potentiel existe : A_VERIFIER.
- Si l'événement est clairement hors périmètre Apec : NON_PERTINENT.
- Si un événement est clairement pertinent pour au moins une mission Apec avec des preuves solides : PERTINENT.

DOSSIER ÉVÉNEMENT :
{_contexte(resultat)}

Retourne UNIQUEMENT un JSON valide :
{{
 "decision_ia_38":"PERTINENT|A_VERIFIER|NON_PERTINENT",
 "confiance_ia_38":0,
 "raison_ia_38":"",
 "resume_evenement_38":"",
 "informations_importantes_38":{{"type":"","objectif":"","public_reel":"","entreprises_recruteurs":"","date_2027":"","lieu":"","organisateur":"","modalites":""}},
 "mission_apec_1_evolution":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_2_recrutement":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "mission_apec_3_eclairage":"FORTE|MOYENNE|FAIBLE|ABSENTE",
 "comparaison_apec_38":"",
 "ce_que_apec_fait_38":"",
 "opportunite_apec_38":"",
 "ecarts_apec_38":"",
 "action_recommandee_38":"",
 "preuve_38":"",
 "analyse_humaine_38":"",
 "apec_gate":"NON_BLOQUANT",
 "apec_mission_match":"FORTE|MOYENNE|FAIBLE|ABSENTE"
}}
"""


def analyser_resultat_38_analyste(resultat):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":"Clé GEMINI_API_KEY absente.","arbitrage_38":"AUCUN","erreur_ia_type":_type_erreur_ia("Clé GEMINI_API_KEY absente.")}
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_38, _prompt_38_analyste(resultat))
        decision, confiance=_normaliser_decision({"decision":data.get("decision_ia_38"),"confiance":data.get("confiance_ia_38",0)})
        return {**data,"modele_ia_38":MODEL_38,"decision_ia_38":decision,"confiance_ia_38":confiance,"raison_ia_38":data.get("raison_ia_38","")}
    except genai_errors.APIError as e:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":f"Gemini 3.8 HTTP {getattr(e,'code','?')} : {str(getattr(e,'message',str(e)))[:700]}","arbitrage_38":"AUCUN","erreur_ia_type":_type_erreur_ia(str(getattr(e,"message",str(e))))}
    except Exception as e:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":f"Gemini 3.8 indisponible : {type(e).__name__} : {str(e)[:700]}","arbitrage_38":"AUCUN","erreur_ia_type":_type_erreur_ia(str(e))}


def _prompt_31_arbitre(candidats):
    dossiers=[]
    for i,r in enumerate(candidats,1):
        dossiers.append({
            "rang":i,"id":r.get("event_id") or r.get("id") or r.get("url"),
            "titre":r.get("titre"),"date":r.get("date"),"lieu":r.get("lieu"),
            "decision_38":r.get("decision_ia_38"),"confiance_38":r.get("confiance_ia_38"),
            "mission_evolution":r.get("mission_apec_1_evolution"),
            "mission_recrutement":r.get("mission_apec_2_recrutement"),
            "mission_marche":r.get("mission_apec_3_eclairage"),
            "resume":r.get("resume_evenement_38"),"raison":r.get("raison_ia_38"),
            "preuve":r.get("preuve_38"),"opportunite":r.get("opportunite_apec_38")
        })
    return f"""
Tu es l'ARBITRE FINAL de la veille Apec.
MODÈLE D'ARBITRAGE : Gemini 3.5 Flash-Lite.
Tu utilises Gemini 3.5 Flash-Lite uniquement pour COMPARER les meilleurs événements déjà analysés par Gemini 3.8.
Tu ne dois pas refaire une analyse complète ni inventer d'information.

RÈGLES INVIOLABLES :
- un événement explicitement hors 16/17/19/23/79/86/87 ne peut jamais être PERTINENT ;
- un événement 2027 non confirmé ne peut jamais être PERTINENT ;
- une localisation ambiguë doit au minimum être A_VERIFIER ;
- une absence de preuve sur le caractère réel de l'événement doit au minimum être A_VERIFIER ;
- tu arbitres les dossiers fournis, tu ne complètes pas les faits par connaissance externe.

Classe les événements par priorité réelle pour l'Apec.
Privilégie les preuves solides, le public cadre / Bac+5 / jeunes diplômés, la présence d'entreprises ou recruteurs, et l'intérêt concret pour les trois missions Apec.
Un événement étudiant peut être retenu s'il touche réellement l'enseignement supérieur et les entreprises / carrières.

ÉVÉNEMENTS À ARBITRER :
{json.dumps(dossiers, ensure_ascii=False, indent=2)}

Retourne UNIQUEMENT :
{{
 "classement":[
   {{"rang_source":1,"priorite":1,"decision_finale":"PERTINENT|A_VERIFIER|NON_PERTINENT","score_final":0,"raison":""}}
 ],
 "synthese":"",
 "preuve_decisive_globale":""
}}
"""


def arbitrer_top_31(candidats):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key or not candidats:
        return {"modele_arbitre_31":MODEL_31,"classement":[],"synthese":"IA indisponible ou aucun candidat."}
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_31, _prompt_31_arbitre(candidats))
        return {**data,"modele_arbitre_31":MODEL_31}
    except Exception as e:
        return {"modele_arbitre_31":MODEL_31,"classement":[],"synthese":f"Arbitrage 3.5 Flash-Lite indisponible : {type(e).__name__}: {str(e)[:700]}"}

def analyser_resultat_38(resultat, dossier):
    api_key=os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":"Clé GEMINI_API_KEY absente.","arbitrage_38":"AUCUN","erreur_ia_type":_type_erreur_ia("Clé GEMINI_API_KEY absente.")}
    try:
        client=genai.Client(api_key=api_key)
        data=_appel_modele(client, MODEL_38, _prompt_38(resultat, dossier))
        arb=str(data.get("arbitrage","AUCUN")).upper()
        if arb not in {"CONFIRMER","RETROGRADER","REJETER"}: arb="AUCUN"
        decision, confiance=_normaliser_decision({"decision":data.get("decision_ia_38"),"confiance":data.get("confiance_ia_38",0)})
        data_gate = _forcer_gate_apec_api(resultat, data)
        decision, confiance = _normaliser_decision({"decision":data_gate.get("decision_ia"),"confiance":data_gate.get("confiance_ia", confiance)})
        if data_gate.get("apec_gate") == "FAIL":
            arb = "REJETER"
        elif data_gate.get("apec_gate") == "VERIFY" and arb == "CONFIRMER":
            arb = "RETROGRADER"
        return {"modele_ia_38":MODEL_38,"arbitrage_38":arb,"decision_ia_38":decision,"confiance_ia_38":confiance,"raison_ia_38":data.get("raison_ia_38", data_gate.get("raison_ia", "")),"resume_evenement_38":data.get("resume_evenement_38", data.get("resume_evenement", "")),"informations_importantes_38":data.get("informations_importantes_38", data.get("informations_importantes", {})),"comparaison_apec_38":data.get("comparaison_apec_38", data.get("comparaison_apec", "")),"ce_que_apec_fait_38":data.get("ce_que_apec_fait_38", data.get("ce_que_apec_fait", "")),"ecarts_apec_38":data.get("ecarts_apec_38", data.get("ecarts_apec", "")),"opportunite_apec_38":data.get("opportunite_apec_38", data.get("opportunite_apec", "")),"analyse_humaine_38":data.get("analyse_humaine_38", ""),"action_recommandee_38":data.get("action_recommandee_38", ""),"preuve_38":data.get("preuve_38", ""),"apec_gate":data_gate.get("apec_gate"),"apec_metier_match":data_gate.get("apec_metier_match"),"apec_fiche_match":data_gate.get("apec_fiche_match"),"apec_mission_match":data_gate.get("apec_mission_match"),"mission_apec_1_evolution":data.get("mission_apec_1_evolution",""),"mission_apec_2_recrutement":data.get("mission_apec_2_recrutement",""),"mission_apec_3_eclairage":data.get("mission_apec_3_eclairage",""),"mission_apec_correspondance":data.get("mission_apec_correspondance",""),"niveau_correspondance_missions":data.get("niveau_correspondance_missions",""),"apec_preuve":data_gate.get("apec_preuve"),"apec_motif_filtre":data_gate.get("apec_motif_filtre")}
    except genai_errors.APIError as e:
        return {"modele_ia_38":MODEL_38,"decision_ia_38":"IA_INDISPONIBLE","confiance_ia_38":0,"raison_ia_38":f"Gemini 3.8 HTTP {getattr(e,'code','?')} : {str(getattr(e,'message',str(e)))[:500]}","arbitrage_38":"AUCUN","erreur_ia_type":_type_erreur_ia(str(getattr(e,"message",str(e))))}
    except Exception as e:
        return {
            "modele_ia_38": MODEL_38,
            "decision_ia_38": "IA_INDISPONIBLE",
            "confiance_ia_38": 0,
            "raison_ia_38": (
                f"Gemini 3.8 indisponible : {type(e).__name__} : "
                f"{str(e)[:700]}. Décision Gemini 3.5 Flash-Lite T3 conservée."
            ),
            "arbitrage_38": "AUCUN",
            "erreur_ia_type": _type_erreur_ia(str(e)),
        }


def analyser_resultat(resultat):
    return analyser_resultat_31(resultat)
