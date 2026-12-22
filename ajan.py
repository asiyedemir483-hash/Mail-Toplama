import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TZ_TR = datetime.timezone(datetime.timedelta(hours=3))


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self._item_depth = 0
        self._in_link = False
        self._current_href = ""
        self._current_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "div":
            classes = attr_map.get("class", "").split()
            if self._item_depth > 0:
                self._item_depth += 1
            elif "fihrist-item" in classes:
                self._item_depth = 1
        elif tag.lower() == "a" and self._item_depth > 0 and not self._in_link:
            href = attr_map.get("href", "").strip()
            if href:
                self._in_link = True
                self._current_href = href
                self._current_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._in_link:
            title = re.sub(r"\s+", " ", "".join(self._current_text)).strip()
            title = re.sub(r"^[–—\-•\s]+", "", title).strip()
            if title and self._current_href:
                self.items.append((title, self._current_href))
            self._in_link = False
            self._current_href = ""
            self._current_text = []
        elif t == "div" and self._item_depth > 0:
            self._item_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._current_text.append(data)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self.chunks.append(text)


def log(message: str) -> None:
    print(message, flush=True)


def clean_text(raw: str, max_len: int | None = None) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if max_len is not None and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def fetch_bytes(url: str, timeout: int = 30, retries: int = 2) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"İstek başarısız ({url}): {last_err}")


def decode_html(raw: bytes, url: str) -> str:
    if "/eskiler/" in url:
        return raw.decode("windows-1254", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes: bytes, source_name: str, limit: int, today_str: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")

    for entry in entries[:limit]:
        def find_txt(names: list[str]) -> str:
            for name in names:
                el = entry.find(name)
                if el is not None and el.text:
                    return el.text.strip()
                el_atom = entry.find(f"{{http://www.w3.org/2005/Atom}}{name}")
                if el_atom is not None and el_atom.text:
                    return el_atom.text.strip()
            return ""

        title = clean_text(find_txt(["title"]))
        link = find_txt(["link"])
        if not link:
            for el in entry.iter():
                if el.tag.endswith("link") and el.attrib.get("href"):
                    link = el.attrib["href"].strip()
                    break
        pub_date = clean_text(find_txt(["pubDate", "published", "updated"])) or today_str
        desc = clean_text(find_txt(["description", "summary", "content"]), max_len=200)
        if title and link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "date": pub_date,
                    "source": source_name,
                    "summary": desc,
                }
            )
    return items


def collect_official_gazette(today_tr: datetime.datetime, status: dict[str, str]) -> list[dict]:
    date_iso = today_tr.strftime("%Y-%m-%d")
    date_display = today_tr.strftime("%d.%m.%Y")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_iso}"
    source_name = "Resmî Gazete"
    log("Resmî Gazete okunuyor...")
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        html_text = decode_html(raw, url)
        parser = FihristParser()
        parser.feed(html_text)
        items: list[dict] = []
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append(
                {
                    "title": title,
                    "url": full_url,
                    "date": date_display,
                    "source": source_name,
                    "summary": "",
                }
            )
        status[source_name] = f"{len(items)} madde"
        log(f"{len(items)} madde alındı (Resmî Gazete)")
        return items
    except Exception as exc:
        status[source_name] = f"Hata: {exc}"
        log(f"Resmî Gazete hatası: {exc}")
        return []


def collect_ogm_rss(today_display: str, status: dict[str, str]) -> list[dict]:
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    source_name = "OGM Duyurular"
    log("OGM RSS okunuyor...")
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        items = parse_rss_items(raw, source_name, limit=15, today_str=today_display)
        status[source_name] = f"{len(items)} madde"
        log(f"{len(items)} madde alındı (OGM)")
        return items
    except Exception as exc:
        status[source_name] = f"Hata: {exc}"
        log(f"OGM RSS hatası: {exc}")
        return []


def collect_google_news(interests: list[str], today_display: str, status: dict[str, str]) -> list[dict]:
    items: list[dict] = []
    for interest in interests:
        query = urllib.parse.quote(f"{interest} when:1d")
        url = f"https://news.google.com/rss/search?q={query}&hl=tr&gl=TR&ceid=TR:tr"
        source_name = f"Google Haberler ({interest})"
        log(f"Google Haberler aranıyor: {interest}...")
        try:
            raw = fetch_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, "Google Haberler", limit=5, today_str=today_display)
            items.extend(found)
            status[source_name] = f"{len(found)} madde"
            log(f"{len(found)} madde alındı ({source_name})")
        except Exception as exc:
            status[source_name] = f"Hata: {exc}"
            log(f"Google Haberler hatası ({interest}): {exc}")
    return items


def collect_extra_feeds(today_display: str, status: dict[str, str]) -> list[dict]:
    feeds = read_lines_file("kaynaklar.txt")
    if not feeds:
        return []
    items: list[dict] = []
    for url in feeds:
        source_name = f"RSS ({urllib.parse.urlparse(url).netloc or url})"
        log(f"Ek RSS okunuyor: {url}...")
        try:
            raw = fetch_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, source_name, limit=10, today_str=today_display)
            items.extend(found)
            status[source_name] = f"{len(found)} madde"
            log(f"{len(found)} madde alındı ({source_name})")
        except Exception as exc:
            status[source_name] = f"Hata: {exc}"
            log(f"Ek RSS hatası ({url}): {exc}")
    return items


def fetch_recent_issue_urls(repo: str, token: str) -> set[str]:
    if not repo or not token:
        return set()
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    log("Son 7 GitHub issue kontrol ediliyor...")
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            issues = json.loads(resp.read().decode("utf-8"))
        seen_urls: set[str] = set()
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                seen_urls.add(match.rstrip(".,;"))
        log(f"Önceki issue'lardan {len(seen_urls)} bağlantı bulundu")
        return seen_urls
    except Exception as exc:
        log(f"Issue geçmişi okunamadı: {exc}")
        return set()


def call_gemini_single(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates yanıtı")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            if not text:
                raise RuntimeError("Boş metin yanıtı")
            return text
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                log(f"Gemini hatası ({model}, deneme {attempt + 1}/3): {exc}. 20 sn bekleniyor...")
                time.sleep(20)
    raise RuntimeError(f"{model} başarısız: {last_err}")


def call_gemini_with_fallback(prompt: str, step_label: str) -> tuple[str, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY tanımlı değil")
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = (
        os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    )
    log(f"Gemini {step_label} ({primary_model})...")
    try:
        text = call_gemini_single(primary_model, api_key, prompt)
        return text, primary_model
    except Exception as primary_err:
        log(f"Yedek modele geçiliyor ({fallback_model})...")
        try:
            text = call_gemini_single(fallback_model, api_key, prompt)
            return text, f"{fallback_model} (yedek; birincil hata: {primary_err})"
        except Exception as fallback_err:
            raise RuntimeError(
                f"Birincil ({primary_model}): {primary_err} | Yedek ({fallback_model}): {fallback_err}"
            )


def extract_json_array(raw_text: str) -> list[dict]:
    start = raw_text.find("[")
    end = raw_text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise ValueError("JSON dizisi bulunamadı")
    parsed = json.loads(raw_text[start : end + 1])
    if not isinstance(parsed, list):
        raise ValueError("JSON kök yapısı dizi değil")
    return parsed


def fetch_page_excerpt(url: str, fallback_summary: str) -> str:
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        html_text = decode_html(raw, url)
        parser = TextExtractor()
        parser.feed(html_text)
        text = re.sub(r"\s+", " ", " ".join(parser.chunks)).strip()
        return text[:1500] if text else fallback_summary
    except Exception:
        return fallback_summary


def send_email(subject: str, markdown_body: str, issue_url: str) -> None:
    gmail_addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_addr or not gmail_pass:
        log("Gmail bilgileri eksik, e-posta atlandı.")
        return

    log("E-posta gönderiliyor...")
    plain_text = f"{markdown_body}\n\nGitHub Issue: {issue_url}"
    html_lines = [
        "<div style='font-family:Arial,sans-serif;line-height:1.5;max-width:720px;'>",
        f"<h2>{html.escape(subject)}</h2>",
    ]
    for line in markdown_body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("### "):
            html_lines.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            html_lines.append(f"<h2>{html.escape(s[3:])}</h2>")
        else:
            link_match = re.match(r"^\*\[([^\]]+)\]\((https?://[^\)]+)\)\*(.*)$", s)
            if link_match:
                title_txt, href_txt, rest_txt = link_match.groups()
                html_lines.append(
                    f"<p><a href='{html.escape(href_txt)}'><strong>{html.escape(title_txt)}</strong></a>"
                    f"{html.escape(rest_txt)}</p>"
                )
            else:
                html_lines.append(f"<p>{html.escape(s)}</p>")
    if issue_url:
        html_lines.append(
            f"<hr><p><a href='{html.escape(issue_url)}'>GitHub Issue bağlantısı</a></p>"
        )
    html_lines.append("</div>")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText("\n".join(html_lines), "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, gmail_pass)
            server.sendmail(gmail_addr, [gmail_addr], msg.as_string())
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def create_github_issue(title: str, body: str) -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    if not repo or not token:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik, issue açılamadı.")
        return ""

    log("GitHub issue açılıyor...")
    payload_dict: dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    issue_url = data.get("html_url", "")
    log(f"Issue açıldı: {issue_url}")
    return issue_url


def format_source_status(status: dict[str, str], model_info: str) -> str:
    lines = ["", "---", "### Kaynak durumu", f"- Kullanılan model: {model_info}"]
    for src, info in status.items():
        lines.append(f"- {src}: {info}")
    return "\n".join(lines)


def main() -> None:
    today_tr = datetime.datetime.now(TZ_TR)
    today_display = today_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {today_display}"

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    log(f"{len(interests)} ilgi alanı yüklendi.")

    source_status: dict[str, str] = {}
    raw_items: list[dict] = []
    raw_items.extend(collect_official_gazette(today_tr, source_status))
    raw_items.extend(collect_ogm_rss(today_display, source_status))
    raw_items.extend(collect_google_news(interests, today_display, source_status))
    raw_items.extend(collect_extra_feeds(today_display, source_status))

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    seen_issue_urls = fetch_recent_issue_urls(repo, token)

    unique_items: list[dict] = []
    seen_urls: set[str] = set()
    for item in raw_items:
        url = item["url"].strip()
        if not url or url in seen_urls or url in seen_issue_urls:
            continue
        seen_urls.add(url)
        item["summary"] = clean_text(item.get("summary", ""), max_len=200)
        unique_items.append(item)
        if len(unique_items) >= 60:
            break

    log(f"Tekilleştirme sonrası {len(unique_items)} madde hazır.")

    if not unique_items:
        body = "Bugün yeni bir madde bulunamadı." + format_source_status(source_status, "çağrılmadı")
        issue_url = create_github_issue(issue_title, body)
        send_email(issue_title, body, issue_url)
        return

    numbered_catalog = [
        {
            "no": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["summary"],
        }
        for idx, it in enumerate(unique_items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre maddeleri seç.\n"
        "Kurallar:\n"
        "- Her ilgi alanı için en ilgili en fazla 3 madde seç (toplamda en fazla 10 madde).\n"
        "- Listede olmayan numara uydurma.\n"
        "- Yalnızca şu JSON formatında yanıt ver, başka açıklama yazma:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(numbered_catalog, ensure_ascii=False)}"
    )

    try:
        sel_text, model_used = call_gemini_with_fallback(selection_prompt, "seçim yapıyor")
        selections = extract_json_array(sel_text)
    except Exception as exc:
        log(f"Gemini seçim hatası: {exc}")
        preview_lines = [
            f"{i + 1}. {it['title']} ({it['source']} · {it['date']}) - {it['url']}"
            for i, it in enumerate(unique_items[:20])
        ]
        fail_body = (
            f"Hata: {exc}\n\n"
            "### Toplanan başlıklar (ilk 20)\n"
            + "\n".join(preview_lines)
            + format_source_status(source_status, "ulaşılamadı")
        )
        issue_url = create_github_issue("Gemini'ye ulaşılamadı", fail_body)
        send_email("Gemini'ye ulaşılamadı", fail_body, issue_url)
        return

    log("Seçim sonrası 5 saniye bekleniyor...")
    time.sleep(5)

    valid_groups: list[dict] = []
    chosen_indices: list[int] = []
    total_chosen = 0
    for grp in selections:
        if not isinstance(grp, dict):
            continue
        interest_name = str(grp.get("ilgi_alani", "")).strip() or "Genel"
        nums = grp.get("maddeler") or []
        clean_nums: list[int] = []
        for n in nums:
            if isinstance(n, int) and 1 <= n <= len(unique_items) and n not in chosen_indices:
                clean_nums.append(n)
                chosen_indices.append(n)
                total_chosen += 1
                if len(clean_nums) >= 3 or total_chosen >= 10:
                    break
        valid_groups.append({"ilgi_alani": interest_name, "maddeler": clean_nums})
        if total_chosen >= 10:
            break

    if not chosen_indices:
        body = "Bugün seçilecek uygun madde bulunamadı." + format_source_status(source_status, model_used)
        issue_url = create_github_issue(issue_title, body)
        send_email(issue_title, body, issue_url)
        return

    log(f"{len(chosen_indices)} madde için sayfa içerikleri getiriliyor...")
    content_map: dict[int, dict] = {}
    for idx in chosen_indices:
        item = unique_items[idx - 1]
        excerpt = fetch_page_excerpt(item["url"], item["summary"])
        content_map[idx] = {
            "no": idx,
            "baslik": item["title"],
            "baglanti": item["url"],
            "kaynak": item["source"],
            "tarih": item["date"],
            "metin": excerpt,
        }

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe günlük bülten (Markdown) yaz. Bilgi uydurma.\n"
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim:\n"
        "- Her ilgi alanı için bir ara başlık: ### <İlgi alanı>\n"
        "- Her madde için: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet; son cümle bu maddenin neden önemli olduğunu açıklasın.\n"
        '- İçeriği olmayan ilgi alanı için tam olarak: "Bugün yeni bir şey yok."\n\n'
        f"İlgi alanları sırası:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Gruplar:\n{json.dumps(valid_groups, ensure_ascii=False)}\n\n"
        f"Maddeler ve metinleri:\n{json.dumps(list(content_map.values()), ensure_ascii=False)}"
    )

    try:
        bulletin_md, model_used_2 = call_gemini_with_fallback(summary_prompt, "özet yazıyor")
        final_model = f"{model_used} / {model_used_2}"
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        preview_lines = [
            f"{i + 1}. {it['title']} ({it['source']} · {it['date']}) - {it['url']}"
            for i, it in enumerate(unique_items[:20])
        ]
        fail_body = (
            f"Hata: {exc}\n\n"
            "### Toplanan başlıklar (ilk 20)\n"
            + "\n".join(preview_lines)
            + format_source_status(source_status, model_used)
        )
        issue_url = create_github_issue("Gemini'ye ulaşılamadı", fail_body)
        send_email("Gemini'ye ulaşılamadı", fail_body, issue_url)
        return

    final_body = bulletin_md.strip() + format_source_status(source_status, final_model)
    issue_url = create_github_issue(issue_title, final_body)
    send_email(issue_title, final_body, issue_url)


if __name__ == "__main__":
    main()
