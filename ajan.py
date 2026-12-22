import datetime
import html
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HTTP_TIMEOUT = 30
GEMINI_TIMEOUT = 180
MAX_ITEMS = 60
MAX_DESC_LEN = 200
MAX_CONTENT_LEN = 1500


class ResmîGazeteParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_item_div = False
        self.div_depth = 0
        self.in_link = False
        self.current_href = ""
        self.current_text = []
        self.items = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        if tag == "div":
            cls = attr_dict.get("class", "")
            if "fihrist-item" in cls.split():
                self.in_item_div = True
                self.div_depth = 1
            elif self.in_item_div:
                self.div_depth += 1
        elif tag == "a" and self.in_item_div:
            self.in_link = True
            self.current_href = attr_dict.get("href", "").strip()
            self.current_text = []

    def handle_endtag(self, tag):
        if tag == "a" and self.in_link:
            title = "".join(self.current_text).strip()
            title = re.sub(r"\s+", " ", title)
            title = title.lstrip("–-— \t")
            if self.current_href and title:
                self.items.append((title, self.current_href))
            self.in_link = False
            self.current_href = ""
            self.current_text = []
        elif tag == "div" and self.in_item_div:
            self.div_depth -= 1
            if self.div_depth <= 0:
                self.in_item_div = False
                self.div_depth = 0

    def handle_data(self, data):
        if self.in_link:
            self.current_text.append(data)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip_tags = {"script", "style", "noscript", "head", "svg"}
        self.skip_depth = 0
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in self.skip_tags:
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in self.skip_tags and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth == 0:
            text = data.strip()
            if text:
                self.chunks.append(text)

    def get_text(self):
        return re.sub(r"\s+", " ", " ".join(self.chunks)).strip()


def log(msg):
    print(msg, flush=True)


def get_turkey_now():
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz)


def http_get(url, headers=None, timeout=HTTP_TIMEOUT, retries=2):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    last_err = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise last_err


def decode_bytes(raw_bytes, force_win1254=False):
    if force_win1254:
        try:
            return raw_bytes.decode("windows-1254")
        except UnicodeDecodeError:
            return raw_bytes.decode("utf-8", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("windows-1254", errors="replace")


def strip_html(text):
    if not text:
        return ""
    text = html.unescape(text)
    parser = TextExtractor()
    parser.feed(text)
    return parser.get_text()


def truncate(text, max_len):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def read_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def parse_rss_or_atom(xml_bytes, source_name, limit):
    text = decode_bytes(xml_bytes)
    root = ET.fromstring(text)
    items = []

    def local_tag(tag):
        return tag.split("}", 1)[-1] if "}" in tag else tag

    rss_items = [el for el in root.iter() if local_tag(el.tag) == "item"]
    if rss_items:
        for el in rss_items[:limit]:
            title = link = pub_date = desc = ""
            for child in el:
                name = local_tag(child.tag)
                val = (child.text or "").strip()
                if name == "title" and not title:
                    title = strip_html(val)
                elif name == "link" and not link:
                    link = val
                elif name in ("pubDate", "date") and not pub_date:
                    pub_date = val
                elif name in ("description", "summary") and not desc:
                    desc = strip_html(val)
            if title and link:
                items.append(
                    {
                        "title": title,
                        "url": link,
                        "date": pub_date,
                        "source": source_name,
                        "description": truncate(desc, MAX_DESC_LEN),
                    }
                )
        return items

    atom_entries = [el for el in root.iter() if local_tag(el.tag) == "entry"]
    for el in atom_entries[:limit]:
        title = link = pub_date = desc = ""
        for child in el:
            name = local_tag(child.tag)
            val = (child.text or "").strip()
            if name == "title" and not title:
                title = strip_html(val)
            elif name == "link" and not link:
                href = child.attrib.get("href", "").strip()
                if href:
                    link = href
            elif name in ("updated", "published") and not pub_date:
                pub_date = val
            elif name in ("summary", "content") and not desc:
                desc = strip_html(val)
        if title and link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "date": pub_date,
                    "source": source_name,
                    "description": truncate(desc, MAX_DESC_LEN),
                }
            )
    return items


def fetch_resmi_gazete(today_str, source_status):
    log("Resmî Gazete okunuyor...")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    try:
        raw = http_get(url)
        html_text = decode_bytes(raw, force_win1254=False)
        parser = ResmîGazeteParser()
        parser.feed(html_text)
        items = []
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append(
                {
                    "title": title,
                    "url": full_url,
                    "date": today_str,
                    "source": "Resmî Gazete",
                    "description": "",
                }
            )
        source_status.append(f"Resmî Gazete: {len(items)} madde alındı.")
        log(f"Resmî Gazete: {len(items)} madde alındı.")
        return items
    except Exception as exc:
        msg = f"Resmî Gazete: Hata ({exc})"
        source_status.append(msg)
        log(msg)
        return []


def fetch_ogm_rss(source_status):
    log("OGM duyuruları okunuyor...")
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = http_get(url)
        items = parse_rss_or_atom(raw, "MEB OGM", 15)
        source_status.append(f"MEB OGM: {len(items)} madde alındı.")
        log(f"MEB OGM: {len(items)} madde alındı.")
        return items
    except Exception as exc:
        msg = f"MEB OGM: Hata ({exc})"
        source_status.append(msg)
        log(msg)
        return []


def fetch_google_news(interests, source_status):
    all_items = []
    for interest in interests:
        log(f"Google Haberler aranıyor: {interest}...")
        encoded = urllib.parse.quote(interest)
        url = (
            f"https://news.google.com/rss/search?q={encoded}+when:1d"
            "&hl=tr&gl=TR&ceid=TR:tr"
        )
        try:
            raw = http_get(url)
            items = parse_rss_or_atom(raw, f"Google Haberler ({interest})", 5)
            source_status.append(f"Google Haberler ({interest}): {len(items)} madde alındı.")
            log(f"Google Haberler ({interest}): {len(items)} madde alındı.")
            all_items.extend(items)
        except Exception as exc:
            msg = f"Google Haberler ({interest}): Hata ({exc})"
            source_status.append(msg)
            log(msg)
    return all_items


def fetch_extra_rss(rss_urls, source_status):
    if not rss_urls:
        return []
    all_items = []
    for url in rss_urls:
        host = urllib.parse.urlparse(url).netloc or url
        log(f"Ek RSS okunuyor: {host}...")
        try:
            raw = http_get(url)
            items = parse_rss_or_atom(raw, host, 10)
            source_status.append(f"RSS ({host}): {len(items)} madde alındı.")
            log(f"RSS ({host}): {len(items)} madde alındı.")
            all_items.extend(items)
        except Exception as exc:
            msg = f"RSS ({host}): Hata ({exc})"
            source_status.append(msg)
            log(msg)
    return all_items


def fetch_previous_issue_urls():
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not repo or not token:
        log("GitHub ortam değişkenleri eksik; önceki issue bağlantıları kontrol edilemiyor.")
        return set()
    log("Önceki 7 issue kontrol ediliyor...")
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = http_get(url, headers=headers)
        issues = json.loads(raw.decode("utf-8"))
        seen = set()
        for issue in issues:
            body = issue.get("body") or ""
            found = re.findall(r"https?://[^\s\)\]>\"']+", body)
            for link in found:
                seen.add(link.rstrip(".,;:"))
        log(f"Önceki issue'lardan {len(seen)} bağlantı bulundu.")
        return seen
    except Exception as exc:
        log(f"Önceki issue'lar okunamadı: {exc}")
        return set()


def fetch_article_text(url):
    try:
        raw = http_get(url, timeout=HTTP_TIMEOUT, retries=2)
        force_win = "/eskiler/" in url
        html_text = decode_bytes(raw, force_win1254=force_win)
        text = strip_html(html_text)
        return truncate(text, MAX_CONTENT_LEN)
    except Exception as exc:
        log(f"Sayfa açılamadı ({url}): {exc}")
        return ""


def call_gemini_single(prompt, model, api_key):
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=GEMINI_TIMEOUT) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    parts = result["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict))


def call_gemini(prompt):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip()
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip()

    if not api_key:
        return None, "none", "GEMINI_API_KEY ortam değişkeni tanımlı değil."

    last_err = None
    for attempt in range(3):
        try:
            log(f"Gemini çağrısı yapılıyor ({primary_model}, deneme {attempt + 1})...")
            text = call_gemini_single(prompt, primary_model, api_key)
            return text, primary_model, None
        except Exception as exc:
            last_err = str(exc)
            log(f"Gemini hatası ({primary_model}): {exc}")
            if attempt < 2:
                log("20 saniye bekleniyor...")
                time.sleep(20)

    if fallback_model and fallback_model != primary_model:
        try:
            log(f"Yedek Gemini modeli deneniyor ({fallback_model})...")
            text = call_gemini_single(prompt, fallback_model, api_key)
            return text, fallback_model, None
        except Exception as exc:
            last_err = f"Ana model ({primary_model}) ve yedek model ({fallback_model}) başarısız: {exc}"
            log(last_err)

    return None, primary_model, last_err


def extract_json_array(text):
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Cevapta JSON dizisi bulunamadı.")
    return json.loads(text[start : end + 1])


def markdown_to_simple_html(md_text):
    lines = md_text.splitlines()
    html_lines = []
    for line in lines:
        escaped = html.escape(line)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^)]+)\)",
            r'<a href="\2">\1</a>',
            escaped,
        )
        escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
        if escaped.startswith("### "):
            html_lines.append(f"<h3>{escaped[4:]}</h3>")
        elif escaped.startswith("## "):
            html_lines.append(f"<h2>{escaped[3:]}</h2>")
        elif escaped.startswith("# "):
            html_lines.append(f"<h1>{escaped[2:]}</h1>")
        elif escaped.startswith("- "):
            html_lines.append(f"<p>&bull; {escaped[2:]}</p>")
        elif escaped.strip() == "":
            html_lines.append("<br>")
        else:
            html_lines.append(f"<p>{escaped}</p>")
    return "\n".join(html_lines)


def create_github_issue(title, body):
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    if not repo or not token:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik; issue açılamadı.")
        return ""
    log("GitHub issue açılıyor...")
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            issue_url = result.get("html_url", "")
            log(f"Issue açıldı: {issue_url}")
            return issue_url
    except Exception as exc:
        log(f"Issue açılamadı: {exc}")
        return ""


def send_email(subject, markdown_body, issue_url):
    address = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not address or not app_password:
        log("GMAIL_ADDRESS veya GMAIL_APP_PASSWORD tanımlı değil; e-posta atlanıyor.")
        return

    log("E-posta gönderiliyor...")
    plain_body = markdown_body
    if issue_url:
        plain_body += f"\n\nGitHub Issue: {issue_url}\n"

    html_body = markdown_to_simple_html(markdown_body)
    if issue_url:
        html_body += f'<hr><p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısı</a></p>'

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = address
    msg["To"] = address
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=HTTP_TIMEOUT) as server:
            server.login(address, app_password)
            server.sendmail(address, [address], msg.as_string())
        log("E-posta başarıyla gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def build_source_status_section(source_status, model_info=None):
    lines = ["## Kaynak durumu"]
    for s in source_status:
        lines.append(f"- {s}")
    if model_info:
        lines.append(f"- Gemini modeli: {model_info}")
    return "\n".join(lines)


def main():
    now_tr = get_turkey_now()
    today_iso = now_tr.strftime("%Y-%m-%d")
    today_tr = now_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {today_tr}"

    log("İlgi alanları okunuyor...")
    interests = read_lines("ilgi_alanlari.txt")
    if not interests:
        log("ilgi_alanlari.txt boş veya bulunamadı.")
    rss_urls = read_lines("kaynaklar.txt")

    source_status = []
    raw_items = []
    raw_items.extend(fetch_resmi_gazete(today_iso, source_status))
    raw_items.extend(fetch_ogm_rss(source_status))
    raw_items.extend(fetch_google_news(interests, source_status))
    raw_items.extend(fetch_extra_rss(rss_urls, source_status))

    seen_previous = fetch_previous_issue_urls()
    unique_items = []
    seen_urls = set()
    for item in raw_items:
        url = item["url"].rstrip(".,;:")
        if url in seen_urls or url in seen_previous:
            continue
        seen_urls.add(url)
        item["description"] = truncate(item.get("description", ""), MAX_DESC_LEN)
        unique_items.append(item)

    items = unique_items[:MAX_ITEMS]
    log(f"Tekilleştirme ve filtreleme sonrası toplam {len(items)} madde kaldı.")

    if not items:
        body = (
            "Bugün yeni madde bulunamadı.\n\n"
            + build_source_status_section(source_status)
        )
        issue_url = create_github_issue(issue_title, body)
        send_email(issue_title, body, issue_url)
        return

    item_lines = []
    for idx, item in enumerate(items, start=1):
        desc = item["description"] or "(açıklama yok)"
        item_lines.append(
            f"{idx}. Başlık: {item['title']} | Kaynak: {item['source']} | "
            f"Tarih: {item['date']} | Açıklama: {desc}"
        )

    selection_prompt = (
        "Aşağıdaki ilgi alanları ve haber/duyuru listesini incele.\n"
        "Her ilgi alanı için en ilgili en fazla 3 maddeyi seç (toplamda en fazla 10 benzersiz madde).\n"
        "Yalnızca listedeki numaraları kullan; listede olmayan madde uydurma.\n"
        "Cevabını SADECE aşağıdaki JSON biçiminde ver, başka açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [numara, numara]}]\n\n'
        "İlgi alanları:\n"
        + "\n".join(f"- {i}" for i in interests)
        + "\n\nListe:\n"
        + "\n".join(item_lines)
    )

    log("Gemini seçim yapıyor...")
    sel_text, sel_model, sel_err = call_gemini(selection_prompt)
    if sel_err or not sel_text:
        fail_title = f"Gemini'ye ulaşılamadı - {today_tr}"
        plain_titles = "\n".join(f"- {it['title']}" for it in items[:20])
        body = (
            f"Gemini seçim çağrısı başarısız oldu.\n\n**Hata:** {sel_err}\n\n"
            + build_source_status_section(source_status, sel_model)
            + "\n\n## Toplanan başlıklar (ilk 20)\n"
            + plain_titles
        )
        issue_url = create_github_issue(fail_title, body)
        send_email(fail_title, body, issue_url)
        return

    try:
        selection = extract_json_array(sel_text)
    except Exception as exc:
        fail_title = f"Gemini'ye ulaşılamadı - {today_tr}"
        plain_titles = "\n".join(f"- {it['title']}" for it in items[:20])
        body = (
            f"Gemini cevabı JSON olarak okunamadı.\n\n**Hata:** {exc}\n\n"
            + build_source_status_section(source_status, sel_model)
            + "\n\n## Toplanan başlıklar (ilk 20)\n"
            + plain_titles
        )
        issue_url = create_github_issue(fail_title, body)
        send_email(fail_title, body, issue_url)
        return

    selected_indices = set()
    normalized_selection = []
    for group in selection:
        if not isinstance(group, dict):
            continue
        interest_name = str(group.get("ilgi_alani", "")).strip()
        nums = group.get("maddeler", [])
        valid_nums = []
        if isinstance(nums, list):
            for n in nums:
                if isinstance(n, int) and 1 <= n <= len(items):
                    valid_nums.append(n)
                    selected_indices.add(n)
        normalized_selection.append({"ilgi_alani": interest_name, "maddeler": valid_nums})

    if not selected_indices:
        log("Seçilen madde yok; ikinci Gemini çağrısı atlanıyor.")
        empty_lines = [f"### {i}\nBugün yeni bir şey yok.\n" for i in interests]
        body = "\n".join(empty_lines) + "\n" + build_source_status_section(source_status, sel_model)
        issue_url = create_github_issue(issue_title, body)
        send_email(issue_title, body, issue_url)
        return

    log("Seçilen maddelerin içerikleri getiriliyor...")
    articles_text = {}
    for idx in sorted(selected_indices):
        it = items[idx - 1]
        content = fetch_article_text(it["url"])
        articles_text[idx] = content if content else it["description"]

    log("İkinci Gemini çağrısı öncesi 5 saniye bekleniyor...")
    time.sleep(5)

    summary_blocks = []
    for group in normalized_selection:
        iname = group["ilgi_alani"]
        nums = group["maddeler"]
        if not nums:
            summary_blocks.append(f"İlgi alanı: {iname}\nMadde yok.")
            continue
        block = [f"İlgi alanı: {iname}"]
        for n in nums:
            it = items[n - 1]
            block.append(
                f"- Başlık: {it['title']}\n"
                f"  Bağlantı: {it['url']}\n"
                f"  Kaynak: {it['source']}\n"
                f"  Tarih: {it['date']}\n"
                f"  Metin: {articles_text.get(n, '')}"
            )
        summary_blocks.append("\n".join(block))

    summary_prompt = (
        "Aşağıdaki seçilmiş maddeleri kullanarak Türkçe bir günlük bülten (Markdown) yaz.\n"
        "Kesin kurallar:\n"
        "- Her ilgi alanı bir ara başlık olsun (### ...).\n"
        "- Her madde tam şu biçimde olsun:\n"
        "  *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet yaz; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n"
        "- Yalnızca verilen metinlere dayan, bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n\n"
        + "\n\n".join(summary_blocks)
    )

    log("Gemini özet yazıyor...")
    sum_text, sum_model, sum_err = call_gemini(summary_prompt)
    model_info = f"seçim={sel_model}, özet={sum_model}"
    if sum_err or not sum_text:
        fail_title = f"Gemini'ye ulaşılamadı - {today_tr}"
        plain_titles = "\n".join(f"- {items[i-1]['title']}" for i in sorted(selected_indices)[:20])
        body = (
            f"Gemini özet çağrısı başarısız oldu.\n\n**Hata:** {sum_err}\n\n"
            + build_source_status_section(source_status, model_info)
            + "\n\n## Seçilen başlıklar\n"
            + plain_titles
        )
        issue_url = create_github_issue(fail_title, body)
        send_email(fail_title, body, issue_url)
        return

    final_body = sum_text.strip() + "\n\n" + build_source_status_section(source_status, model_info)
    issue_url = create_github_issue(issue_title, final_body)
    send_email(issue_title, final_body, issue_url)
    log("İşlem tamamlandı.")


if __name__ == "__main__":
    main()
