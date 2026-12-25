import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FEEDS = [
    ("The New York Times (Technology)", "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml"),
    ("The Washington Post (Technology)", "https://feeds.washingtonpost.com/rss/business/technology"),
]

PAYWALL_MARKERS = (
    "subscribe to continue reading",
    "already a subscriber",
    "create a free account to continue",
    "sign in to continue reading",
    "log in to continue",
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript", "nav", "footer", "header"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript", "nav", "footer", "header") and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag.lower() in ("p", "div", "br", "li", "h1", "h2", "h3"):
            self.parts.append(" ")

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self):
        text = html.unescape("".join(self.parts))
        return re.sub(r"\s+", " ", text).strip()


def log(msg):
    print(msg, flush=True)


def now_tr():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def fetch_bytes(url, timeout=30, retries=2, headers=None):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"{url} alınamadı: {last_err}")


def fetch_previous_urls(repo, token):
    seen = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = fetch_bytes(url, headers=headers)
        issues = json.loads(raw.decode("utf-8", errors="replace"))
        pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            for found in pattern.findall(issue.get("body") or ""):
                seen.add(found.rstrip(".,;"))
    except Exception as exc:
        log(f"Önceki issue bağlantıları okunamadı: {exc}")
    return seen


def parse_rss(raw_bytes, source_name):
    items = []
    root = ET.fromstring(raw_bytes)
    for entry in root.findall(".//item")[:20]:
        title = (entry.findtext("title") or "").strip()
        link = (entry.findtext("link") or "").strip()
        desc_raw = entry.findtext("description") or ""
        desc = re.sub(r"<[^>]+>", " ", html.unescape(desc_raw))
        desc = re.sub(r"\s+", " ", desc).strip()[:400]
        pub_date = (entry.findtext("pubDate") or "").strip()[:25]
        if title and link:
            items.append({
                "source": source_name,
                "title": re.sub(r"\s+", " ", html.unescape(title)),
                "url": link,
                "summary": desc,
                "date": pub_date,
            })
    return items


def check_article_access(url):
    try:
        raw = fetch_bytes(url, timeout=20, retries=1)
        html_text = raw.decode("utf-8", errors="replace")
        extractor = TextExtractor()
        extractor.feed(html_text)
        text = extractor.get_text()
        lower = text.lower()
        is_paywalled = any(marker in lower for marker in PAYWALL_MARKERS)
        is_accessible = (not is_paywalled) and len(text) >= 800
        return is_accessible, text[:2500]
    except Exception:
        return False, ""


def pick_article(source_name, feed_url, seen_urls):
    log(f"{source_name} taranıyor...")
    try:
        raw = fetch_bytes(feed_url, timeout=30, retries=2)
        items = parse_rss(raw, source_name)
    except Exception as exc:
        log(f"{source_name} RSS hatası: {exc}")
        return None

    fresh = [it for it in items if it["url"].rstrip(".,;") not in seen_urls]
    candidates = fresh if fresh else items
    if not candidates:
        return None

    for item in candidates[:8]:
        accessible, excerpt = check_article_access(item["url"])
        if accessible:
            item["access_note"] = "Açık erişim kontrolü geçti"
            item["excerpt"] = excerpt
            log(f"{source_name}: açık erişimli makale bulundu -> {item['title']}")
            return item

    fallback = candidates[0]
    fallback["access_note"] = "Tam metin doğrulaması yapılamadı (RSS özeti eklendi)"
    fallback["excerpt"] = fallback["summary"]
    log(f"{source_name}: açık metin doğrulanamadı, ilk güncel makale seçildi.")
    return fallback


def summarize_with_gemini(articles):
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    model = (os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash").strip()
    if not api_key or not articles:
        return ""

    log("Gemini Türkçe özet ve mini sözlük hazırlıyor...")
    prompt = (
        "Aşağıdaki New York Times ve Washington Post makalelerini yalnızca verilen bilgilere dayanarak "
        "işle. Bilgi uydurma, başlıkları ve bağlantıları aynen koru.\n\n"
        "Çıktıyı şu Markdown biçiminde hazırla:\n"
        "1. Her makale için gazete adını alt başlık (###) yap, başlığı bağlantı olarak ver ve altına "
        "3-4 cümlelik akıcı bir Türkçe özet yaz.\n"
        "2. Tüm makalelerin özetlerinden sonra '### Mini Sözlük (Önemli İngilizce Kelimeler)' başlığı aç.\n"
        "   Verilen İngilizce başlık ve metinlerde gerçekten geçen 6-8 önemli veya ileri seviye kelime/kalıp seç.\n"
        "   Her maddeyi tam şu biçimde yaz:\n"
        "   - **kelime/kalıp** — Türkçe karşılığı (kısa bağlam açıklaması) | Örnek: *kısa İngilizce cümle*\n\n"
        f"Makaleler:\n{json.dumps(articles, ensure_ascii=False)}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}, ensure_ascii=False).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        return ""


def build_bulletin(articles, gemini_text, date_str):
    lines = [f"## Günlük ABD Basını Seçkisi - {date_str}", ""]
    if gemini_text:
        lines.append(gemini_text)
        lines.append("")
        lines.append("### Kaynak Bağlantıları")
    for art in articles:
        lines.append(f"### {art['source']}")
        lines.append(f"*[{art['title']}]({art['url']})*")
        if art.get("date"):
            lines.append(f"Tarih: {art['date']}")
        lines.append(f"Durum: {art['access_note']}")
        if not gemini_text and art.get("summary"):
            lines.append(art["summary"])
        lines.append("")
    return "\n".join(lines).strip()


def create_github_issue(repo, token, owner, title, body):
    if not repo or not token:
        return ""
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            issue_url = data.get("html_url", "")
            log(f"GitHub issue açıldı: {issue_url}")
            return issue_url
    except Exception as exc:
        log(f"Issue açılamadı: {exc}")
        return ""


def send_email(subject, body_md, issue_url):
    gmail_addr = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    gmail_pass = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not gmail_addr or not gmail_pass:
        log("E-posta atlandı (GMAIL_ADDRESS veya GMAIL_APP_PASSWORD tanımlı değil).")
        return

    plain = body_md + (f"\n\nGitHub Issue: {issue_url}" if issue_url else "")

    html_lines = ["<html><body>"]
    in_list = False
    for line in body_md.splitlines():
        s = line.strip()
        if not s:
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append("<br>")
            continue

        if s.startswith("### "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append(f"<h2>{html.escape(s[3:])}</h2>")
        elif s.startswith("- "):
            if not in_list:
                html_lines.append("<ul>")
                in_list = True
            esc = html.escape(s[2:])
            esc = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", esc)
            esc = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", esc)
            esc = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', esc)
            html_lines.append(f"<li>{esc}</li>")
        else:
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            esc = html.escape(s)
            esc = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", esc)
            esc = re.sub(r"\*\[([^\]]+)\]\(([^)]+)\)\*", r'<em><a href="\2">\1</a></em>', esc)
            esc = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", esc)
            esc = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', esc)
            html_lines.append(f"<p>{esc}</p>")

    if in_list:
        html_lines.append("</ul>")
    if issue_url:
        html_lines.append(f'<p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısı</a></p>')
    html_lines.append("</body></html>")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.set_content(plain)
    msg.add_alternative("\n".join(html_lines), subtype="html")

    try:
        log("E-posta gönderiliyor...")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, gmail_pass)
            server.send_message(msg)
        log("E-posta başarıyla gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main():
    date_tr = now_tr().strftime("%d.%m.%Y")
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()

    seen_urls = fetch_previous_urls(repo, token)
    articles = []
    for source_name, feed_url in FEEDS:
        art = pick_article(source_name, feed_url, seen_urls)
        if art:
            articles.append(art)

    if not articles:
        body = "Bugün RSS akışlarından makale alınamadı."
        issue_url = create_github_issue(repo, token, owner, f"ABD Basını - {date_tr}", body)
        send_email(f"ABD Basını - {date_tr}", body, issue_url)
        return

    gemini_text = summarize_with_gemini(articles)
    bulletin = build_bulletin(articles, gemini_text, date_tr)
    title = f"ABD Basını Seçkisi - {date_tr}"
    issue_url = create_github_issue(repo, token, owner, title, bulletin)
    send_email(title, bulletin, issue_url)


if __name__ == "__main__":
    main()
