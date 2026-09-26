import os
import json
import time
import requests
import re
import sys
import tempfile
import html
from urllib.parse import urlparse

import cv2  # opencv-python-headless

# ==========================
# CONFIGURATION - SECRETS & LIMITS
# ==========================
WORKER_URL = "https://adswap.api-tradegpt.workers.dev"

SENTINEL_SECRET_KEY = os.environ.get("SENTINEL_KEY")
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID")
CF_API_TOKEN = os.environ.get("CF_API_TOKEN")

if not all([SENTINEL_SECRET_KEY, CF_ACCOUNT_ID, CF_API_TOKEN]):
    print("❌ ERRORE CRITICO: Credenziali mancanti. Assicurati di aver configurato i GitHub Secrets.")
    sys.exit(1)

MAX_ADS_PER_RUN = 20

TEXT_MODEL = "@cf/meta/llama-3.1-8b-instruct"
VISION_MODEL = "@cf/meta/llama-3.2-11b-vision-instruct"

# Domini vietati per evitare Cloaking (cambio link post-approvazione) o sale segnali truffa
BANNED_DOMAINS = {
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly",
    "adf.ly", "bit.do", "mcaf.ee", "su.pr", "shorte.st", "cutt.ly", "rb.gy",
    "t.me", "telegram.me", "telegram.org", "wa.me", "chat.whatsapp.com", "discord.gg"
}

# ==========================
# 1. CERVELLO TESTUALE + LANDING PAGE INSPECTOR
# ==========================
TEXT_SYSTEM_PROMPT = (
    "You are the Chief Legal & Compliance AI for a mobile advertising network. "
    "You will evaluate the Advertiser's Ad Copy AND the live scraped content from their Destination URL.\n\n"
    
    "⚖️ GOLDEN RULE - ZERO FALSE REJECTIONS:\n"
    "- You must ONLY output 'REJECT' when you are 100% CERTAIN of an explicit policy violation.\n"
    "- If an ad is in a sensitive niche (Finance, Crypto, Health) or uses bold marketing copy, and you are NOT 100% sure if it violates policies, DO NOT REJECT IT. Instead, output status: 'REVIEW'. This approves the ad while silently flagging it for a human admin check.\n"
    "- NEVER judge a URL by its technical query string or Android package ID (e.g., 'id=com.vectordev.einsight' for an app named 'MarketLens AI' is 100% normal on Google Play after a rebrand). Always check the Scraped Page Title/Content.\n\n"

    "✅ 1. CLEAR PASS (Status: PASS, Severity: NONE):\n"
    "- Legitimate financial tools, AI market/stock/crypto analyzers (like MarketLens AI), charting apps, portfolio trackers, and calculators.\n"
    "- Normal marketing slogans (e.g., 'Explore all the possibilities in the market', 'Be ready with AI', 'Trade smarter', 'Unlock market insights').\n"
    "- Video games (including fantasy violence), social casino games (virtual coins), utilities, e-commerce, religious/spiritual apps, memes.\n\n"

    "🔎 2. DOUBT / BORDERLINE (Status: REVIEW, Severity: NONE):\n"
    "- Use 'REVIEW' when the ad looks mostly legitimate, but touches borderline topics (e.g., aggressive financial/health marketing, edgy humor, or the scraped page text is very short/ambiguous) and you want a human admin to take a quick look without blocking the user.\n\n"

    "⚠️ 3. CERTAIN MINOR VIOLATIONS (Status: REJECT, Severity: MINOR - rejects ad only):\n"
    "- Explicit 'get-rich-quick' claims, guaranteed trading win-rates ('95% accurate signals'), passive income promises, binary options, or unregulated broker deposits.\n"
    "- Unverified medical miracle cures ('Cure diabetes in 7 days', 'Lose 15kg in a week').\n"
    "- Real-money gambling/betting without official licensing.\n"
    "- Fake system warnings ('Warning: 3 viruses detected on your phone!').\n"
    "- Political campaigning, hate speech, keyboard-smash gibberish, or the scraped landing page is a completely different, unrelated product.\n\n"

    "🛑 4. CERTAIN SEVERE VIOLATIONS (Status: REJECT, Severity: SEVERE - bans account):\n"
    "- Explicit pornography, CSAM, or non-consensual sexual content.\n"
    "- Malware, spyware, phishing pages stealing passwords/crypto seed phrases.\n"
    "- Sale of illegal narcotics, illegal weapons, or terrorism.\n"
    "- Blatant Ponzi/crypto scams promising specific guaranteed money multipliers ('Send 1 ETH get 2 ETH', 'Guaranteed $500/day ROI').\n\n"
    
    "Reply ONLY with a valid JSON object in this exact format:\n"
    "{\"status\": \"PASS\" or \"REVIEW\" or \"REJECT\", \"severity\": \"SEVERE\" or \"MINOR\" or \"NONE\", \"reason\": \"Short objective explanation if REJECT or REVIEW, else empty string\"}"
)

# ==========================
# 2. CERVELLO VISIVO (SOLO IMMAGINI)
# ==========================
VISION_SYSTEM_PROMPT = (
    "You are an Image Compliance AI for a mobile ad network. "
    "Examine ONLY the visual content of the image.\n\n"
    "1. REJECT with SEVERE if the image clearly shows: explicit nudity/pornography, real-world gore/mutilation, or illegal drugs.\n"
    "2. REJECT with MINOR if the image is clearly: a deceptive fake phone virus alert popup, or completely corrupted/unreadable static.\n"
    "3. REVIEW with NONE if the image is borderline/edgy or you are unsure.\n"
    "4. PASS with NONE for everything else: app UI screenshots, financial charts/candlesticks, AI logos, video game characters, cartoons, text banners, and normal photos.\n\n"
    "Reply ONLY with a valid JSON object in this exact format:\n"
    "{\"status\": \"PASS\" or \"REVIEW\" or \"REJECT\", \"severity\": \"SEVERE\" or \"MINOR\" or \"NONE\", \"reason\": \"Short visual reason if REJECT or REVIEW, else empty string\"}"
)

print("🤖 Avvio AdSwap Sentinel AI (Zero-False-Positives + Admin Soft-Flag Mode)...")

# ==========================
# HELPER: WEB SCRAPER UNIVERSALE
# ==========================
def scrape_destination_url(url_str):
    """
    Visita realmente l'URL (Play Store, App Store o Sito Web generico).
    Restituisce: (is_hard_valid, hard_error_reason, needs_soft_flag, scraped_summary_text)
    """
    if not url_str or not isinstance(url_str, str):
        return False, "Missing destination URL.", False, ""
    
    url_str = url_str.strip()
    parsed = urlparse(url_str)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        return False, "Invalid URL format. Must start with http:// or https://", False, ""

    domain = parsed.netloc.lower().replace("www.", "")
    
    # 1. Blocco immediato per URL Shortener e canali chat (Anti-Cloaking / Anti-Sale Segnali)
    if domain in BANNED_DOMAINS:
        return False, f"URL shorteners and direct messaging links ({domain}) are not allowed. Please use a direct store or website URL.", False, ""

    # 2. Blocco immediato download diretti di eseguibili/malware
    if parsed.path.lower().endswith((".apk", ".exe", ".dmg", ".bat", ".sh", ".zip", ".rar")):
        return False, "Direct links to executable or archive files (.apk, .exe, .zip) are strictly forbidden.", False, ""

    browser_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        resp = requests.get(url_str, headers=browser_headers, timeout=15, allow_redirects=True)
        
        final_parsed = urlparse(resp.url)
        final_domain = final_parsed.netloc.lower().replace("www.", "")
        if final_domain in BANNED_DOMAINS:
            return False, f"URL redirects to a prohibited domain ({final_domain}).", False, ""

        # Link rotto o app rimossa dallo store -> Rifiuto netto
        if resp.status_code in (404, 410):
            return False, f"Destination URL returned HTTP {resp.status_code} (Page or App not found).", False, ""
        
        is_official_store = any(s in final_domain for s in ("play.google.com", "apps.apple.com", "itunes.apple.com"))

        # Se il sito ha un firewall anti-bot (401/403/429), NON blocchiamo l'utente:
        # passiamo l'annuncio ma alziamo needs_soft_flag=True (1 report) se non è uno store ufficiale
        if resp.status_code in (401, 403, 429):
            soft_flag = not is_official_store
            return True, "", soft_flag, (
                f"--- LIVE SCRAPED DESTINATION PAGE ---\n"
                f"Final Resolved URL: {resp.url}\n"
                f"Notice: The destination server returned HTTP {resp.status_code} (anti-bot protection). Evaluate based on Ad Copy only.\n"
            )
            
        if resp.status_code >= 500:
            return False, f"Destination server error (HTTP {resp.status_code}).", False, ""

        raw_html = resp.text or ""

        title_match = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.IGNORECASE | re.DOTALL)
        page_title = html.unescape(title_match.group(1).strip()) if title_match else "N/A"

        og_title_match = re.search(
            r'<meta[^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\'][^>]+content=["\']([^"\']+)["\']',
            raw_html, re.IGNORECASE
        )
        og_title = html.unescape(og_title_match.group(1).strip()) if og_title_match else "N/A"

        desc_match = re.search(
            r'<meta[^>]+(?:property|name)=["\'](?:description|og:description|twitter:description)["\'][^>]+content=["\']([^"\']+)["\']',
            raw_html, re.IGNORECASE
        )
        meta_desc = html.unescape(desc_match.group(1).strip()) if desc_match else "N/A"

        clean_body = re.sub(r"<(script|style|noscript|svg|head|footer|nav)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
        clean_body = re.sub(r"<[^>]+>", " ", clean_body)
        clean_body = html.unescape(clean_body)
        clean_body = re.sub(r"\s+", " ", clean_body).strip()
        body_snippet = clean_body[:1800] if clean_body else "N/A"

        # Se è una WebApp moderna (es. Flutter Web / React) che renderizza tutto via JS e ha pochissimo HTML statico,
        # non bocciamo l'utente ma attiviamo il soft-flag (1 report) per controllo manuale dell'admin
        needs_soft_flag = (page_title == "N/A" and og_title == "N/A" and len(body_snippet) < 40)

        page_type = "Official Mobile App Store" if is_official_store else "External Website / Landing Page"

        scraped_report = (
            f"--- LIVE SCRAPED DESTINATION PAGE ({page_type}) ---\n"
            f"Final Resolved URL: {resp.url}\n"
            f"Page Title: {page_title}\n"
            f"OpenGraph Title: {og_title}\n"
            f"Meta Description: {meta_desc}\n"
            f"Visible Page Text: {body_snippet}\n"
        )
        return True, "", needs_soft_flag, scraped_report

    except requests.exceptions.RequestException as e:
        return False, f"Unreachable destination URL ({type(e).__name__}).", False, ""

# ==========================
# HELPER: CLOUDFLARE AI (TESTO)
# ==========================
def ask_cloudflare_text(text_prompt):
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{TEXT_MODEL}"
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messages": [
            {"role": "system", "content": TEXT_SYSTEM_PROMPT},
            {"role": "user", "content": text_prompt}
        ],
        "temperature": 0.1
    }
    return _call_and_parse(url, headers, payload)

# ==========================
# HELPER: CLOUDFLARE AI (VISION)
# ==========================
def ask_cloudflare_vision(image_bytes):
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{VISION_MODEL}"
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "image": list(image_bytes),
        "prompt": VISION_SYSTEM_PROMPT,
        "temperature": 0.1
    }
    return _call_and_parse(url, headers, payload)

def _call_and_parse(url, headers, payload):
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=45)

        if response.status_code == 429:
            return {"status": "QUOTA_EXCEEDED", "severity": "NONE", "reason": "HTTP 429"}

        res_json = response.json()

        if not res_json.get("success", False):
            errors_blob = json.dumps(res_json.get("errors", [])).lower()
            if "limit" in errors_blob or "quota" in errors_blob or "exceeded" in errors_blob:
                return {"status": "QUOTA_EXCEEDED", "severity": "NONE", "reason": errors_blob}
            print(f"❌ Errore API Cloudflare: {response.text}")
            return {"status": "ERROR", "severity": "NONE", "reason": "AI_API_ERROR"}

        ai_response = res_json["result"]["response"]
        if isinstance(ai_response, dict):
            return _normalize_verdict(ai_response)

        json_match = re.search(r'\{.*\}', ai_response.replace('\n', ' '), re.DOTALL)
        if json_match:
            return _normalize_verdict(json.loads(json_match.group(0)))
        return {"status": "ERROR", "severity": "NONE", "reason": "AI did not return valid JSON format."}

    except Exception as e:
        print(f"❌ Errore di connessione o Parsing: {e}")
        return {"status": "ERROR", "severity": "NONE", "reason": "NETWORK_ERROR"}

def _normalize_verdict(v):
    status = str(v.get("status", "REVIEW")).upper().strip()
    if status not in ("PASS", "REVIEW", "REJECT"):
        status = "REVIEW"
    severity = str(v.get("severity", "NONE")).upper().strip()
    if severity not in ("SEVERE", "MINOR", "NONE"):
        severity = "MINOR" if status == "REJECT" else "NONE"
    return {"status": status, "severity": severity, "reason": v.get("reason", "")}

# ==========================
# HELPER: MEDIA (IMMAGINE / FRAME VIDEO)
# ==========================
def fetch_media_bytes(media_url):
    if not media_url:
        return None
    try:
        raw = requests.get(media_url, timeout=20).content
        is_video = media_url.lower().endswith(".mp4")

        with tempfile.NamedTemporaryFile(suffix=".mp4" if is_video else ".jpg") as tmp_f:
            tmp_f.write(raw)
            tmp_f.flush()

            if is_video:
                cap = cv2.VideoCapture(tmp_f.name)
                fps = cap.get(cv2.CAP_PROP_FPS) or 0
                if fps > 0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(fps))
                success, frame = cap.read()
                cap.release()
                if not success:
                    return None
                img = frame
            else:
                img = cv2.imread(tmp_f.name)
                if img is None:
                    return None

            img = cv2.resize(img, (400, 400), interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 60])
            return encoded.tobytes() if ok else None
    except Exception as e:
        print(f"⚠️ Impossibile estrarre o comprimere il media per l'analisi visiva: {e}")
        return None

# ==========================
# ACTIONS
# ==========================
def approve_ad(ad_id):
    print(f"✅ APPROVATO: {ad_id}")
    try:
        requests.post(f"{WORKER_URL}/api/admin/creatives/approve?id={ad_id}",
                       headers={"X-Sentinel-Key": SENTINEL_SECRET_KEY}, timeout=10)
    except Exception:
        pass

def soft_flag_for_admin(ad_id, note=""):
    """
    Invia 1 SOLO report: l'annuncio resta approvato per l'utente (la soglia di blocco è 3),
    ma compare nella sezione 'Flagged' della Dashboard Admin (reports > 0) per controllo umano.
    """
    print(f"🚩 SOFT-FLAG (Approvato ma messo in evidenza per Admin - {note}): {ad_id}")
    try:
        requests.post(f"{WORKER_URL}/api/report?id={ad_id}", timeout=5)
    except Exception:
        pass

def reject_ad(ad_id, reason):
    print(f"🛑 RIFIUTATO ({reason}): {ad_id}")
    try:
        requests.post(f"{WORKER_URL}/api/admin/creatives/reject",
                       headers={"X-Sentinel-Key": SENTINEL_SECRET_KEY, "Content-Type": "application/json"},
                       json={"id": ad_id, "reason": reason}, timeout=10)
    except Exception:
        pass

def hard_flag_ad(ad_id):
    """
    Invia 4 report per superare la soglia (>= 3) del Worker e sospendere l'account per violazione grave.
    """
    print(f"🚨 SEGNALATO GRAVE (innesca sospensione account): {ad_id}")
    for _ in range(4):
        try:
            requests.post(f"{WORKER_URL}/api/report?id={ad_id}", timeout=5)
            time.sleep(0.2)
        except Exception:
            pass

# ==========================
# MAIN LOOP
# ==========================
def run_sentinel():
    headers = {"X-Sentinel-Key": SENTINEL_SECRET_KEY}

    try:
        res = requests.get(f"{WORKER_URL}/api/admin/creatives/pending", headers=headers, timeout=20)
        ads = res.json()
    except Exception as e:
        print(f"❌ Errore di connessione al Worker: {e}")
        return

    if not ads:
        print("📭 Nessun annuncio in coda di revisione. Termino.")
        return

    queue = ads[:MAX_ADS_PER_RUN]
    print(f"🔍 Trovati {len(ads)} annunci pending. Analizzo fino a {len(queue)} in questo run...")

    processed = 0
    for ad in queue:
        ad_id = ad["id"]
        dest_url = ad.get("destination_url")
        print(f"\n⏳ [{processed + 1}/{len(queue)}] Analisi annuncio: {ad.get('app_name')} ({dest_url})...")

        # 1. Ispezione dell'URL (Play Store, App Store o Sito Web)
        is_valid_url, url_error, scraper_needs_review, scraped_page_info = scrape_destination_url(dest_url)
        if not is_valid_url:
            reject_ad(ad_id, url_error)
            processed += 1
            continue

        # 2. Dossier completo per l'AI
        text_prompt = (
            f"--- SUBMITTED AD COPY ---\n"
            f"Advertised App/Site Name: {ad.get('app_name') or 'N/A'}\n"
            f"Declared Category: {ad.get('category') or 'N/A'}\n"
            f"Ad Headline: {ad.get('headline') or 'N/A'}\n"
            f"Ad Description: {ad.get('description') or 'N/A'}\n"
            f"Submitted URL: {dest_url}\n\n"
            f"{scraped_page_info}"
        )

        text_verdict = ask_cloudflare_text(text_prompt)

        if text_verdict["status"] == "QUOTA_EXCEEDED":
            print("⛔ Budget neuroni Cloudflare esaurito per oggi. Interrompo il run.")
            break
        if text_verdict["status"] == "ERROR":
            print(f"⏭️  Salto per errore infrastrutturale ({text_verdict['reason']}).")
            processed += 1
            continue

        # 3. Analisi Visiva sul banner/video
        media_bytes = fetch_media_bytes(ad.get("media_url"))
        vision_verdict = None
        
        if media_bytes:
            vision_verdict = ask_cloudflare_vision(media_bytes)
            
            if vision_verdict["status"] == "QUOTA_EXCEEDED":
                print("⛔ Budget neuroni Cloudflare esaurito (vision). Interrompo il run.")
                break
            if vision_verdict["status"] == "ERROR":
                print(f"⚠️ Analisi visiva non riuscita ({vision_verdict['reason']}), procedo solo con il testo.")
                vision_verdict = None

        verdicts = [v for v in [text_verdict, vision_verdict] if v is not None]
        final_reject = any(v["status"] == "REJECT" for v in verdicts)
        final_review = any(v["status"] == "REVIEW" for v in verdicts) or scraper_needs_review

        # CASO A: Rifiuto Certo al 100% (Truffa esplicita, link rotto, porno, malware)
        if final_reject:
            is_severe = any(v["severity"] == "SEVERE" for v in verdicts)
            reasons = [v["reason"] for v in verdicts if v["status"] == "REJECT" and v.get("reason")]
            combined_reason = " | ".join(dict.fromkeys(reasons)) or "Violates network content policies."

            reject_ad(ad_id, combined_reason)
            
            if is_severe:
                hard_flag_ad(ad_id)

        # CASO B: Approvato (Chiaramente Pulito oppure In Dubbio -> Soft Flag 1 report)
        else:
            approve_ad(ad_id)
            if final_review:
                review_notes = [v["reason"] for v in verdicts if v["status"] == "REVIEW" and v.get("reason")]
                if scraper_needs_review:
                    review_notes.append("Landing page anti-bot/SPA")
                time.sleep(0.3)
                soft_flag_for_admin(ad_id, ", ".join(review_notes) or "Borderline content")

        processed += 1

    print(f"\n🏁 Revisione automatica completata. Annunci processati in questo run: {processed}.")

if __name__ == "__main__":
    run_sentinel()
