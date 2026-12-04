import os
import json
import re
import sys
import shutil
import subprocess
import tempfile
import time
import io
import zipfile
import csv
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup

st.set_page_config(page_title="IR Webcast Transcriber", page_icon="🎧", layout="centered")
if "code" in st.query_params or "error" in st.query_params:
    from google_drive_integration import _google_oauth_callback
    _google_oauth_callback()
def autostart_signature(media_url):
    """HMAC over the media URL with the shared OAuth state secret (set in both Cloud and Mac Secrets).

    Only the Cloud app's "Macで自動処理" button can produce it, so other sites linking to
    localhost cannot start paid processing on the Mac app."""
    import hashlib
    import hmac
    try:
        secret = str(st.secrets.get("GOOGLE_OAUTH_STATE_SECRET", "") or "")
    except Exception:
        secret = ""
    if len(secret) < 24:
        return ""
    return hmac.new(secret.encode(), ("autostart:" + media_url).encode(), hashlib.sha256).hexdigest()[:32]


if "media" in st.query_params:
    # Opened from the bookmarklet or the Cloud app's Mac button: pre-fill and go to the webcast page.
    import hmac as _hmac
    _media = str(st.query_params.get("media", ""))
    _sig = autostart_signature(_media)
    _auto = str(st.query_params.get("auto", ""))
    # Accept the Cloud→Mac button (signed per URL) or the user's own bookmarklet (fixed token shown only in this app).
    st.session_state["autostart_requested"] = bool(_auto) and any(
        sig and _hmac.compare_digest(sig, _auto) for sig in (_sig, autostart_signature("bookmarklet:v1")))
    if st.session_state["autostart_requested"]:
        # The token proves the request came from the user's own bookmarklet or Mac button,
        # so skip APP_PASSWORD (the password itself never goes into a URL).
        st.session_state["app_unlocked"] = True
    st.session_state["webcast_url"] = _media
    st.session_state["prefill_src"] = str(st.query_params.get("src", ""))[:500]
    st.session_state["prefill_title"] = str(st.query_params.get("title", ""))[:200]
    if st.query_params.get("paste"):
        # The bookmarklet copied the full article text to the clipboard: wait for it to be pasted.
        st.session_state["autostart_requested"] = False
        st.session_state["awaiting_paste_notice"] = True
    st.session_state["ir_page"] = "🎧 IR Webcast 文字起こし"
    st.query_params.clear()


def _app_password():
    try:
        return str(st.secrets.get("APP_PASSWORD", "") or "")
    except Exception:
        return ""


if _app_password() and not st.session_state.get("app_unlocked"):
    import hmac
    entered = st.text_input("アプリのパスワード", type="password", key="app_password_input")
    if entered and hmac.compare_digest(entered, _app_password()):
        st.session_state["app_unlocked"] = True
        st.rerun()
    if entered:
        st.error("パスワードが違います。")
    st.stop()
page = st.radio("機能を選択", ["📄 PDF → 全文翻訳 → Google Drive", "📑 Earnings + Follow-up 統合", "🎧 IR Webcast 文字起こし", "🌐 TXT・Google Docs 全文翻訳"], horizontal=True, key="ir_page")
if page == "📄 PDF → 全文翻訳 → Google Drive":
    from pdf_pipeline import main as pdf_pipeline_main
    pdf_pipeline_main()
    st.stop()
if page == "📑 Earnings + Follow-up 統合":
    from merge_calls import main as merge_calls_main
    merge_calls_main()
    st.stop()
if page == "🌐 TXT・Google Docs 全文翻訳":
    # Streamlit reruns app.py on every interaction, but Python imports are cached.
    # runpy executes the translation page afresh on every rerun, preventing a blank page.
    import runpy
    from pathlib import Path
    runpy.run_path(str(Path(__file__).resolve().parent / "translation_page.py"), run_name="__main__")
    st.stop()

st.title("🎧 IR Webcast Transcriber")
st.caption("音声取得はStreamlit、文字起こしは外部API。YouTube / Vimeo / SmartVision IR / Gridow / Q4録画リンク / Q4字幕M3U8 / MP3 / M3U8 / TS / IR webcastページ / IR Webcasting、英・中・韓・日に対応。")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/151 Safari/537.36"
OPENAI_TRANSCRIBE_URL = "https://api.openai.com/v1/audio/transcriptions"


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout)[-6000:])
    return p


def kind(url):
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "m3u8"
    if path.endswith(".ts"):
        return "ts"
    if path.endswith((".mp3", ".m4a", ".aac", ".wav", ".ogg", ".flac")):
        return "audio"
    if path.endswith((".mp4", ".webm", ".mov", ".mkv")):
        return "video"
    return None




def is_q4_recording_link(url):
    """Q4 static.events recording URLs often have no media file extension."""
    parsed = urlparse(url)
    return (parsed.scheme in ("http", "https")
            and parsed.hostname == "static.events.q4inc.com"
            and re.search(r"/videos/[^/]+/videoRecordingLink[^/]*$", parsed.path, re.I) is not None)


def _bounded_command(cmd, timeout=1200):
    """Never keep an unbounded video decoder or stdout buffer alive."""
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=timeout, check=True)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"動画処理が{timeout}秒でタイムアウトしました") from exc
    except subprocess.CalledProcessError as exc:
        err=(exc.stderr or b"").decode("utf-8", errors="replace")
        raise RuntimeError(f"メディア処理エラー: {err[-1200:]}") from exc


def _q4_transcode_stream(url, out_path, referer=None, timeout=1200):
    """Decode only the audio stream; no MP4 download and no in-memory video."""
    from urllib.parse import urlsplit
    parsed=urlsplit(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("メディアURLはHTTP(S)である必要があります")
    # Use a finite duration and retry budget, so broken CDN connections do not hang.
    referer=referer or f"{parsed.scheme}://{parsed.netloc}/"
    cmd=["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-rw_timeout", "30000000", "-user_agent", UA,
         "-headers", f"Referer: {referer}\r\n",
         "-reconnect", "1", "-reconnect_streamed", "1",
         "-reconnect_delay_max", "5", "-i", url,
         "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "32k", str(out_path)]
    try:
        _bounded_command(cmd,timeout=timeout)
        if not out_path.is_file() or out_path.stat().st_size < 1000:
            raise RuntimeError("抽出した音声が空です")
        return out_path
    except Exception:
        out_path.unlink(missing_ok=True)
        raise


def _q4_yt_dlp_media_urls(url):
    """Extract media URLs without downloading the full video."""
    cmd=[sys.executable,"-m","yt_dlp","--no-playlist","--no-warnings",
         "--skip-download","-f","bestaudio/best","--get-url",url]
    result=subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=90)
    if result.returncode:
        raise RuntimeError((result.stderr or "yt-dlpで解析できません")[-600:])
    return [line.strip() for line in result.stdout.splitlines()
            if line.strip().startswith(("https://","http://"))]


def q4_recording_audio_get(url, out_path):
    """Q4 extensionless links: avoid full video download, with bounded fallbacks."""
    errors=[]
    resolved=url
    content_type=""
    # HEAD does not download the video; some CDNs reject HEAD, so it is optional.
    try:
        with requests.head(url, headers={"User-Agent":UA,"Accept":"*/*"},
                           allow_redirects=True, timeout=(8,15)) as response:
            if response.ok:
                resolved=response.url
                content_type=response.headers.get("Content-Type","").lower()
    except requests.RequestException as exc:
        errors.append(f"HEAD: {str(exc)[-200:]}")

    candidates=[]
    if "text/html" not in content_type and "application/json" not in content_type:
        candidates.append(resolved)
    if yt_dlp_available():
        try:
            candidates.extend(_q4_yt_dlp_media_urls(url))
        except Exception as exc:
            errors.append(f"yt-dlp URL解析: {str(exc)[-400:]}")
    # A Q4 URL can resolve to an HTML player, not an actual media file.
    try:
        if not candidates or "text/html" in content_type or "application/json" in content_type:
            nested,_=discover_nested_player_media(resolved,max_depth=2)
            candidates.extend(nested[:10])
    except Exception as exc:
        errors.append(f"プレイヤー解析: {str(exc)[-400:]}")
    if resolved not in candidates:
        candidates.append(resolved)
    if url not in candidates:
        candidates.append(url)
    for candidate in dict.fromkeys(candidates):
        try:
            return _q4_transcode_stream(candidate,out_path,referer=url)
        except Exception as exc:
            errors.append(f"音声ストリーム: {str(exc)[-450:]}")
    # yt-dlp's audio-only downloader can handle segmented streams that FFmpeg cannot.
    # Unlike the old implementation, never fetch a 1GB+ source MP4 as fallback.
    if yt_dlp_available():
        try:
            temp_dir=out_path.parent / "q4_audio_only"
            temp_dir.mkdir(exist_ok=True)
            template=str(temp_dir / "audio.%(ext)s")
            _bounded_command([sys.executable,"-m","yt_dlp","--no-playlist",
                              "--no-progress","--retries","3","--fragment-retries","5",
                              "--socket-timeout","30","-f","bestaudio/best",
                              "--max-filesize","700M","-o",template,url],timeout=1200)
            sources=[x for x in temp_dir.iterdir() if x.is_file()
                     and not x.name.endswith((".part",".ytdl"))]
            if sources:
                _bounded_command(["ffmpeg","-nostdin","-y","-hide_banner",
                                  "-loglevel","error","-i",str(sources[0]),
                                  "-map","0:a:0","-vn","-ac","1","-ar","16000",
                                  "-c:a","libmp3lame","-b:a","32k",str(out_path)],timeout=1200)
                if out_path.exists() and out_path.stat().st_size>1000:
                    return out_path
        except Exception as exc:
            errors.append(f"音声のみ取得: {str(exc)[-500:]}")
        finally:
            shutil.rmtree(out_path.parent / "q4_audio_only",ignore_errors=True)
    raise RuntimeError("Q4録画リンクから音声を取得できませんでした。\n"
                       "動画全体をメモリに読み込まずに複数方式を試しました。\n"
                       + "\n".join(errors[-6:]))


def is_gridow_page(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "wms.gridow.com" or host.endswith(".gridow.com")


def gridow_audio_get(page_url, out_path):
    """Resolve embedded Gridow webcast media with bounded fallbacks.

    Never download entire videos into Python memory. All media is converted to
    compact MP3, preserving the existing transcription pipeline.
    """
    errors = []
    if yt_dlp_available():
        # yt-dlp can recognize dynamically configured iframe players that do
        # not expose an .m3u8 literal in the parent page HTML.
        try:
            template = str(out_path.with_suffix(".%(ext)s"))
            cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist",
                   "--no-warnings", "--socket-timeout", "25", "--retries", "2",
                   "--fragment-retries", "2", "--referer", page_url,
                   "--user-agent", UA, "-x", "--audio-format", "mp3",
                   "--audio-quality", "5", "-o", template, page_url]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, timeout=900, check=True)
            if out_path.exists() and out_path.stat().st_size:
                return out_path
            errors.append("yt-dlpは音声ファイルを生成しませんでした")
        except subprocess.TimeoutExpired:
            errors.append("yt-dlp: 15分の制限時間を超過")
        except subprocess.CalledProcessError as exc:
            errors.append("yt-dlp: " + (exc.stderr or "unknown")[-500:])
        except Exception as exc:
            errors.append("yt-dlp: " + str(exc)[-400:])
        out_path.unlink(missing_ok=True)

    try:
        candidates, player_pages = discover_nested_player_media(page_url, max_depth=3)
        if not candidates:
            candidates = discover_media(page_url)
        for player in player_pages[:6]:
            if yt_dlp_available():
                try:
                    template = str(out_path.with_suffix(".%(ext)s"))
                    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist",
                           "--socket-timeout", "20", "--retries", "1",
                           "--referer", page_url, "-x", "--audio-format", "mp3",
                           "-o", template, player]
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   text=True, timeout=480, check=True)
                    if out_path.exists() and out_path.stat().st_size:
                        return out_path
                except Exception as exc:
                    errors.append("iframe yt-dlp: " + str(exc)[-250:])
                out_path.unlink(missing_ok=True)
        for candidate in candidates[:12]:
            try:
                return ffmpeg_get(candidate, out_path)
            except Exception as exc:
                errors.append("media: " + str(exc)[-350:])
                out_path.unlink(missing_ok=True)
    except Exception as exc:
        errors.append("HTML/iframe探索: " + str(exc)[-450:])
    raise RuntimeError(
        "Gridowの配信音声を自動取得できませんでした。"
        "ページがJavaScript実行・ログイン・地域制限・DRMを必要とする可能性があります。"
        "ブラウザの開発者ツール > Network > Mediaで実際のm3u8/mp4/mp3を確認してください。\n"
        + "\n".join(errors[-5:])
    )


def is_caption_m3u8(url):
    """Q4等の字幕HLS manifestをURLから早期判定（?token=… 付きの署名URLも対象）。"""
    path = urlparse(url).path.lower()
    return path.endswith(".m3u8") and any(x in path for x in ("/captions/", "subtitle", "caption"))


Q4_DVR = "https://dvr.events.q4inc.com"


def q4_meeting_id(url):
    """events.q4inc.com/attendee/<id> → <id> (the meeting ID the Q4 player uses for its replay)."""
    parsed = urlparse((url or "").strip())
    if (parsed.hostname or "").lower() != "events.q4inc.com":
        return ""
    match = re.search(r"/attendee/(\d{5,})", parsed.path)
    return match.group(1) if match else ""


def q4_event_media(meeting_id):
    """Replay HLS of a Q4 event, resolved the same way the Q4 player does (no registration needed).

    dvr.events.q4inc.com/<id>/recording-started-latest.json gives masterKey; the playable URL is
    the DVR host plus masterKey without its first three segments (ivs/v1/<account>)."""
    r = requests.get(f"{Q4_DVR}/{meeting_id}/recording-started-latest.json",
                     headers={"User-Agent": UA, "Referer": "https://events.q4inc.com/"}, timeout=20)
    expired = ("Q4の配信直後用の録画（DVR）を取得できません。配信から時間が経ち削除された可能性があります。"
               "Q4のページを開いてリプレイを再生し（視聴登録を求められたら登録）、ブックマークレットを押してください。"
               "再生中の録画URLが送られ、自動で処理されます。")
    # The DVR copy exists only for a while after the live event; afterwards it answers 404 or a 200 with an error body.
    if r.status_code != 200:
        raise RuntimeError(f"{expired}（HTTP {r.status_code}）")
    try:
        info = r.json()
    except ValueError:
        raise RuntimeError(expired)
    key = info.get("masterKey") or ""
    if not key.endswith(".m3u8"):
        raise RuntimeError(expired)
    return {"url": f"{Q4_DVR}/" + "/".join(key.split("/")[3:]),
            "recording_started_at": info.get("recordingStartedAt", ""),
            "duration_seconds": info.get("playlistDuration")}


SPEAKER_RE = re.compile(r"^(?:[A-Z][A-Za-z.'\-]+(?: [A-Z][A-Za-z.'\-]+){0,4}|OPERATOR|Operator)\s*:")


def page_transcript(page_url):
    """Full call transcript published on the IR page itself (e.g. microsoft.com/investor/events/...).

    Uses the largest text block with many paragraphs and repeated "SPEAKER NAME:" labels. The official text is
    more accurate than speech recognition and needs no transcription API. Returns text or ""."""
    try:
        soup = BeautifulSoup(fetch_html(page_url).text, "html.parser")
    except Exception:
        return ""
    best = ""
    for block in soup.find_all(["div", "section", "article"]):
        paragraphs = block.find_all("p")
        if len(paragraphs) < 60:
            continue
        lines = [p.get_text(" ", strip=True) for p in paragraphs]
        lines = [x for x in lines if x]
        if "END" in lines:
            lines = lines[:len(lines) - lines[::-1].index("END")]  # drop page buttons after the closing "END"
        speakers = sum(1 for x in lines if SPEAKER_RE.match(x))
        text = "\n\n".join(lines)
        if speakers >= 5 and len(text) >= 20000 and len(text) > len(best):
            best = text
    return best


def is_logmi(url):
    return (urlparse((url or "").strip()).hostname or "").endswith("logmi.jp")


def logmi_article(url):
    """Public part of a logmi Finance transcript: title, description, section text, and locked sections.

    Sections after the lock (usually the Q&A) are shown only to logged-in members, so a server fetch gets the
    prepared remarks only; the bookmarklet copies the full text from the user's own logged-in browser instead."""
    cache = st.session_state.setdefault("logmi_cache", {})
    if url in cache:
        return cache[url]
    info = {"title": "", "description": "", "text": "", "locked": []}
    try:
        html = fetch_html(url).text
        soup = BeautifulSoup(html, "html.parser")
        og = soup.find("meta", attrs={"property": "og:title"})
        desc = soup.find("meta", attrs={"name": "description"})
        info["title"] = (og.get("content") if og else (soup.title.get_text(strip=True) if soup.title else "")) or ""
        info["description"] = (desc.get("content") if desc else "") or ""
        parts = []
        for section in soup.find_all("section", id=re.compile(r"^s\d+$")):
            lines = [x.get_text(" ", strip=True) for x in section.find_all(["h2", "h3", "p"])]
            parts.append("\n\n".join(x for x in lines if x))
        info["text"] = "\n\n".join(x for x in parts if x)
        # Section list in the page data: "lock":0 marks a members-only section.
        info["locked"] = re.findall(r'\\"heading\\":\\"([^"\\]+)\\",\\"lock\\":0\b', html)
    except Exception:
        pass
    cache[url] = info
    return info


def mostly_japanese(text):
    sample = (text or "")[:5000]
    jp = sum(1 for ch in sample if "\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff")
    return bool(sample) and jp / len(sample) > 0.3


def _jstream_from_player_html(html):
    """J-Stream player config (jstream_t3.PlayerFactoryIF.create({b: ".../www50/<publisher>/...", m: base64 id}))
    -> the "jstream:www50:<publisher>:<id>" URL that yt-dlp's JStream extractor takes."""
    import base64
    b = re.search(r"""\bb:\s*["']([^"']+)["']""", html)
    m = re.search(r"""\bm:\s*["']([^"']+)["']""", html)
    if not (b and m):
        return ""
    server = re.search(r"/(www\d+)/([a-z0-9]+)/", "/" + b.group(1))
    try:
        mid = base64.b64decode(m.group(1)).decode().strip()
    except Exception:
        return ""
    return f"jstream:{server.group(1)}:{server.group(2)}:{mid}" if server and mid.isdigit() else ""


def jstream_videos(page_url):
    """J-Stream videos on an IR page, in page order (newest first on most IR pages), including ones that open in a
    pop-up (<a data-url="https://api01-platform.stream.co.jp/apiservice/plt3/...">, e.g. rohm.co.jp).
    Each item: {"jstream", "title", "player", "qa_pdf"}; qa_pdf is a Q&A PDF listed next to the video."""
    host = (urlparse(page_url).hostname or "").lower()
    found = []
    try:
        if host.endswith(("stream.co.jp", "stream.ne.jp")):
            found.append((page_url, None))
        else:
            html = fetch_html(page_url).text
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup.find_all(["a", "button", "div", "span", "iframe", "li"]):
                for attr in ("data-url", "data-src", "href", "src", "data-video"):
                    value = tag.get(attr) or ""
                    if "stream.co.jp/apiservice/" in value and value not in [u for u, _ in found]:
                        found.append((urljoin(page_url, value), tag))
            if not found and "PlayerFactoryIF" in html:
                inline = _jstream_from_player_html(html)
                if inline:
                    title = soup.title.get_text(" ", strip=True) if soup.title else ""
                    return [{"jstream": inline, "title": title, "player": page_url, "qa_pdf": ""}]
    except Exception:
        return []
    videos = []
    for player, tag in found[:10]:
        try:
            html = fetch_html(player).text
        except Exception:
            continue
        target = _jstream_from_player_html(html)
        if not target:
            continue
        title = re.search(r"<title>(.*?)</title>", html, re.S)
        qa_pdf = ""
        group = tag.find_parent(["ul", "ol", "table", "section"]) if tag is not None else None
        for a in (group.find_all("a", href=True) if group is not None else []):
            label = a.get_text(" ", strip=True)
            if a["href"].lower().split("?")[0].endswith(".pdf") and re.search(r"Q\s*&\s*A|質疑|ＱＡ|Ｑ＆Ａ", label, re.I):
                qa_pdf = urljoin(page_url, a["href"])
                break
        videos.append({"jstream": target, "title": title.group(1).strip() if title else "", "player": player,
                       "qa_pdf": qa_pdf})
    return videos


def is_registration_webcast(url):
    """OpenExchange event pages / Knovio players: viewing needs the user's own registration, and the media URL
    is requested inside a nested cross-origin player, so neither this server nor the bookmarklet can see it."""
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(("open-exchange.net", "knowledgevision.com", "knovio.com")) and not kind(url)


REGISTRATION_WEBCAST_HELP = (
    "このページは**登録制のWebcast（OpenExchange／Knovio）**です。音声はログインした人のブラウザの中の、"
    "さらに別ドメインの枠の中で読み込まれるため、このアプリからもブックマークレットからも見えません。\n\n"
    "次の手順で取り込めます（2〜3分）：\n"
    "1. Chromeでページを開き、ご自身で登録（またはSign In）して、Webcastの再生を始めます。\n"
    "2. `⌥⌘I`（Option＋Command＋I）で開発者ツールを開き、**Network**タブのフィルタ欄に `m3u8` と入力します。\n"
    "3. 一覧の**一番上の行**（`sequence_…m3u8` など）を右クリック →「Copy」→「Copy URL」。\n"
    "4. コピーしたURLを、このアプリの「URL」欄に貼って「文字起こし開始」を押します。\n\n"
    "URLには有効期限があるので、コピーしたらその日のうちに処理してください。"
)


def is_chotline(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "c-hotline.net" or host.endswith(".c-hotline.net")


def chotline_media(page_url):
    """Company Hotline (c-hotline.net) on-demand conference -> {"url", "title", "text"}.

    The viewer page (/Viewer/Default/<id>) frames /docs/co/arc/<code>/, whose player reads ../project.json:
    {"audio": ".\\src\\media\\x.mp3"} or {"video": ...} (Windows-style paths, relative to <code>/)."""
    path = urlparse(page_url).path
    m = re.search(r"(/docs/co/[^/]+/[^/]+/)", path)
    if m:
        base = urljoin(page_url, m.group(1))
    else:
        soup = BeautifulSoup(fetch_html(page_url).text, "html.parser")
        frame = soup.find("iframe", id="ifrm_conf_body") or next(
            (f for f in soup.find_all("iframe") if "/docs/co/" in (f.get("src") or "")), None)
        if frame is None:
            raise RuntimeError("Company Hotlineのページから説明会のプレイヤーが見つかりませんでした。"
                               "ライブ配信前・会員限定の可能性があります。")
        base = urljoin(page_url, frame["src"])
        sub = re.search(r"(/docs/co/[^/]+/[^/]+/)", urlparse(base).path)
        base = urljoin(base, sub.group(1)) if sub else base.rsplit("/", 1)[0] + "/"
    r = requests.get(urljoin(base, "project.json"), headers={"User-Agent": UA, "Referer": base}, timeout=20)
    r.raise_for_status()
    meta = r.json()

    def resolve(value):
        value = (value or "").strip().replace("\\", "/")
        if not value:
            return ""
        return value if value.startswith("http") else urljoin(base, value.lstrip("./"))

    media = resolve(meta.get("audio")) or resolve(meta.get("video"))
    if not media:
        raise RuntimeError("Company Hotlineの説明会に音声・動画が登録されていません（公開前の可能性があります）。")
    text = ""
    if meta.get("text"):
        # Slide-synced script ("<s1>...<s2>..."), when the company published one.
        try:
            raw = requests.get(resolve(meta["text"]), headers={"User-Agent": UA, "Referer": base}, timeout=20).text
            text = "\n\n".join(part.strip() for part in re.split(r"<s\d+>", raw) if part.strip())
        except Exception:
            text = ""
    title = " ".join(x for x in (meta.get("companyName"), meta.get("presentationTitle")) if x)
    company = re.sub(r"^\s*(株式会社|\(株\)|（株）)\s*|\s*(株式会社|\(株\)|（株）)\s*$", "", meta.get("companyName") or "").strip()
    # Handouts are usually named <company><YYMMDD>_n.pdf (e.g. resonac261111_1.pdf) = the presentation date.
    footer = json.dumps(meta.get("player") or {}, ensure_ascii=False)
    day = re.search(r"[a-z_-](\d{2})(\d{2})(\d{2})(?:_\d+)?\.pdf", footer, re.I)
    date = ""
    if day and 1 <= int(day.group(2)) <= 12 and 1 <= int(day.group(3)) <= 31:
        date = f"20{day.group(1)}-{day.group(2)}-{day.group(3)}"
    return {"url": media, "title": title, "text": text, "company": company,
            "period": (meta.get("presentationTitle") or "").replace("決算説明会", "").strip(), "date": date}


def brightcove_player_url(page_url):
    """Brightcove player URL for a page that embeds <video data-video-id data-account> (e.g. group.softbank).

    The page HTML has no .m3u8/.mp4; the player builds them, so build the player URL and let yt-dlp resolve it."""
    parsed = urlparse(page_url)
    if (parsed.hostname or "").endswith("players.brightcove.net"):
        return page_url
    try:
        html = fetch_html(page_url).text
    except Exception:
        return ""
    m = re.search(r"players\.brightcove\.net/(\d+)/([A-Za-z0-9_-]+)_([A-Za-z0-9_-]+)/index\.html\?[^\"'<>]*?videoId=(\d+)", html)
    if m:
        return f"https://players.brightcove.net/{m.group(1)}/{m.group(2)}_{m.group(3)}/index.html?videoId={m.group(4)}"
    for tag in re.findall(r"<video[^>]*data-video-id=[^>]*>", html):
        attr = lambda name: (re.search(name + r'="([^"]+)"', tag) or [None, ""])[1]
        if attr("data-video-id").isdigit() and attr("data-account").isdigit():
            return (f"https://players.brightcove.net/{attr('data-account')}/{attr('data-player') or 'default'}_"
                    f"{attr('data-embed') or 'default'}/index.html?videoId={attr('data-video-id')}")
    return ""


def yt_dlp_generic_audio_get(url, out_path, referer=None):
    """Audio only via yt-dlp for embedded players (Brightcove and others yt-dlp knows). Returns (path, title)."""
    template = str(out_path.with_suffix(".%(ext)s"))
    cmd = [sys.executable, "-m", "yt_dlp", "--no-config", "--no-playlist", "--no-progress",
           "--socket-timeout", "25", "--retries", "3", "--fragment-retries", "5",
           "--concurrent-fragments", "4", "--user-agent", UA]
    if referer:
        cmd += ["--referer", referer]
    # Lowest-bitrate audio track is plenty for speech; the transcription chunks are 32 kbps anyway.
    cmd += ["-f", "ba[abr<=100]/ba/worst", "-x", "--audio-format", "mp3", "--audio-quality", "64K",
            "--print", "before_dl:%(title)s", "--no-simulate", "-o", template, url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise RuntimeError("yt-dlpでの音声取得が30分でタイムアウトしました")
    if p.returncode or not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        raise RuntimeError("yt-dlpで音声を取得できませんでした: " + (p.stderr or p.stdout)[-800:])
    title = next((x.strip() for x in p.stdout.splitlines() if x.strip()), "")
    return out_path, title


NOT_PLAYERS = ("googletagmanager.com", "doubleclick.net", "google-analytics.com", "facebook.com",
               "twitter.com", "linkedin.com", "addtoany.com", "recaptcha", "cookie")


def q4_replay_audio_get(media_url, out_path):
    """ffmpeg reads the replay HLS sequentially (about 1/4 of the call length); explain DVR-side failures."""
    try:
        return ffmpeg_get(media_url, out_path)
    except Exception as exc:
        raise RuntimeError("Q4の録画サーバーから音声を取得できませんでした。録画サーバーが一時的にエラーを返すことがあるため、"
                           "時間をおいて再実行してください。\n" + str(exc)[-600:]) from exc


def playable_hls(candidate, referer):
    """True when an m3u8 is an audio/video playlist (variants or media segments), not WebVTT captions."""
    try:
        r = requests.get(candidate, headers={"User-Agent": UA, "Referer": referer}, timeout=10)
    except requests.RequestException:
        return False
    if r.status_code >= 400 or "#EXTM3U" not in r.text[:200]:
        return False
    body = r.text
    if "#EXT-X-STREAM-INF" in body:
        return True
    segments = [x for x in body.splitlines() if x.strip() and not x.startswith("#")]
    return bool(segments) and not all(".vtt" in x.lower() or ".webvtt" in x.lower() for x in segments)


def media_for_caption_url(caption_url, page_url=""):
    """Never transcribe captions: find the real audio/video for a subtitles/captions m3u8.

    1. The Q4 event page the URL came from (bookmarklet passes it) → Q4 replay.
    2. Sibling and parent playlists next to the captions file (master/playlist/index…)."""
    meeting = q4_meeting_id(page_url)
    q4_error = None
    if meeting:
        try:
            return q4_event_media(meeting)
        except Exception as exc:
            q4_error = exc
    parsed = urlparse(caption_url)
    parts = parsed.path.split("/")
    names = ("master.m3u8", "playlist.m3u8", "index.m3u8", "main.m3u8", "video.m3u8", "audio.m3u8", "stream.m3u8")
    for up in range(0, 3):
        base = "/".join(parts[:len(parts) - 1 - up])
        if not base:
            break
        for name in names:
            candidate = parsed._replace(path=f"{base}/{name}").geturl()
            if candidate != caption_url and playable_hls(candidate, page_url or caption_url):
                return {"url": candidate, "recording_started_at": "", "duration_seconds": None}
    raise RuntimeError("字幕ファイル（subtitles.m3u8）は文字起こしに使いません。対応する音声・動画が見つかりませんでした。"
                       + (str(q4_error) if q4_error else
                          "Q4のイベントページのURL（https://events.q4inc.com/attendee/番号）をそのまま貼ってください。"))


def caption_m3u8_to_text(url):
    """HLS WebVTT字幕manifestを直接テキスト化する。

    subtitles.m3u8 は音声ではないためffmpeg→MP3に渡してはいけない。
    manifestから .vtt / subtitle segmentを取得し、時刻・WEBVTT制御行・HTMLタグを除去する。
    """
    sess = requests.Session()
    headers = {"User-Agent": UA, "Accept": "*/*"}
    r = sess.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    body = r.text
    if "#EXTM3U" not in body:
        raise RuntimeError("字幕URLはM3U8 manifestとして取得できませんでした。")

    # master playlistなら子playlistへ降りる。字幕manifestでは通常1階層だけ。
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    child_m3u8 = [urljoin(url, x) for x in lines if not x.startswith("#") and ".m3u8" in x.lower()]
    if child_m3u8:
        return caption_m3u8_to_text(child_m3u8[0])

    segs = [urljoin(url, x) for x in lines if not x.startswith("#")]
    if not segs:
        raise RuntimeError("字幕M3U8内に字幕セグメントがありません。")

    cues = []
    seen = set()
    for seg in segs:
        rr = sess.get(seg, headers=headers, timeout=30)
        rr.raise_for_status()
        txt = rr.content.decode("utf-8", errors="replace").lstrip("\ufeff")
        # WebVTT cueを行ベースでクリーンアップ。
        for line in txt.splitlines():
            x = line.strip()
            if not x or x == "WEBVTT" or x.startswith(("NOTE", "STYLE", "REGION", "X-TIMESTAMP-MAP")):
                continue
            if "-->" in x or re.fullmatch(r"\d+", x):
                continue
            x = re.sub(r"<[^>]+>", "", x).strip()
            if not x:
                continue
            # HLS字幕は境界で同じcueが再掲されることがあるので連続重複を除く。
            if cues and cues[-1] == x:
                continue
            key = (seg, x)
            if key in seen:
                continue
            seen.add(key)
            cues.append(x)
    if not cues:
        raise RuntimeError("字幕セグメントは取得できましたが、本文を抽出できませんでした。")
    return "\n".join(cues)

def is_youtube(url):
    value = (url or "").strip()
    host = urlparse(value if "://" in value else "https://" + value).netloc.lower()
    return "youtube.com" in host or "youtu.be" in host or "youtube-nocookie.com" in host


def is_vimeo(url):
    host = urlparse(url).netloc.lower()
    return host == "vimeo.com" or host.endswith(".vimeo.com") or host == "player.vimeo.com"


def yt_dlp_available():
    p = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return p.returncode == 0


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None


_HLS_PICKY_FLAG = None


def ffmpeg_hls_args():
    """Newer ffmpeg rejects HLS segments with unusual extensions (Brightcove uses .m4f).

    Disable that check only where this ffmpeg has the option; older builds neither have nor need it."""
    global _HLS_PICKY_FLAG
    if _HLS_PICKY_FLAG is None:
        try:
            help_text = subprocess.run(["ffmpeg", "-hide_banner", "-h", "demuxer=hls"], capture_output=True,
                                       text=True, timeout=15).stdout
        except Exception:
            help_text = ""
        _HLS_PICKY_FLAG = ["-extension_picky", "0"] if "extension_picky" in help_text else []
    return _HLS_PICKY_FLAG


def hls_parallel_get(url, out_path, referer=None, workers=8):
    """Plain-TS HLS: download the segments in parallel, join them, then transcode the local file.

    Some CDNs (e.g. Qumu) answer each segment quickly but ffmpeg fetches them one by one with new
    connections, so a 30-minute call took 20+ minutes. Encrypted / fMP4 playlists are left to ffmpeg."""
    import concurrent.futures
    import shutil
    import threading
    headers = {"User-Agent": UA, "Referer": referer or url}
    playlist = requests.get(url, headers=headers, timeout=20)
    playlist.raise_for_status()
    text = playlist.text
    if "#EXT-X-STREAM-INF" in text:
        # Master playlist: the lowest-bandwidth variant carries the same audio.
        variants, bw = [], None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                bw = int(m.group(1)) if m else 10 ** 12
            elif line and not line.startswith("#") and bw is not None:
                variants.append((bw, urljoin(playlist.url, line)))
                bw = None
        if not variants or "TYPE=AUDIO" in text:
            raise RuntimeError("variant playlist not supported")
        return hls_parallel_get(min(variants)[1], out_path, referer=referer or url, workers=workers)
    if "#EXT-X-MAP" in text or re.search(r"#EXT-X-KEY:(?!.*METHOD=NONE)", text) or "#EXT-X-ENDLIST" not in text:
        raise RuntimeError("fMP4 / encrypted / live playlist")
    # Segments as (url, Range header or None). With #EXT-X-BYTERANGE (e.g. Knovio) every "segment" is a slice of
    # one big file: fetching each URL whole would download that file hundreds of times (this crashed the Cloud app).
    # So merge the slices of each file into one ranged request per file.
    entries, pending, next_offset = [], None, {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-BYTERANGE:"):
            pending = line.split(":", 1)[1]
        elif line and not line.startswith("#"):
            seg = urljoin(playlist.url, line)
            if pending:
                length, _, offset = pending.partition("@")
                start = int(offset) if offset else next_offset.get(seg, 0)
                end = start + int(length) - 1
                next_offset[seg] = end + 1
                entries.append((seg, start, end))
            else:
                entries.append((seg, None, None))
            pending = None
    if not entries:
        raise RuntimeError("no segments")
    segments, spans = [], {}
    for seg, start, end in entries:
        if start is None:
            segments.append((seg, None))
        elif seg not in spans:
            spans[seg] = [start, end]
            segments.append((seg, spans[seg]))
        else:
            spans[seg][0] = min(spans[seg][0], start)
            spans[seg][1] = max(spans[seg][1], end)
    segments = [(seg, f"bytes={span[0]}-{span[1]}" if span else None) for seg, span in segments]
    local = threading.local()

    # Each segment streams straight to its own file: never hold the video in RAM (Streamlit Cloud has ~1 GB).
    parts_dir = out_path.parent / (out_path.stem + "_hls_parts")
    parts_dir.mkdir(exist_ok=True)
    limit = 1_500_000_000
    received = [0]
    lock = threading.Lock()

    def fetch(item):
        index, (seg, byte_range) = item
        session = getattr(local, "session", None) or requests.Session()
        local.session = session
        target = parts_dir / f"{index:06d}.ts"
        for attempt in range(4):
            try:
                with session.get(seg, headers=dict(headers, **({"Range": byte_range} if byte_range else {})),
                                 timeout=(15, 120), stream=True) as r:
                    r.raise_for_status()
                    with target.open("wb") as f:
                        for block in r.iter_content(chunk_size=256 * 1024):
                            f.write(block)
                            with lock:
                                received[0] += len(block)
                                if received[0] > limit:
                                    raise MemoryError("配信が1.5GBを超えたため中断しました。")
                return target
            except MemoryError:
                raise
            except Exception:
                if attempt == 3:
                    raise
    joined = out_path.with_suffix(".source.ts")
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            files = list(pool.map(fetch, enumerate(segments)))
        with joined.open("wb") as out:
            for part in files:
                with part.open("rb") as f:
                    shutil.copyfileobj(f, out, 1024 * 1024)
                part.unlink(missing_ok=True)
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(joined),
                        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
                        str(out_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800)
    finally:
        joined.unlink(missing_ok=True)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("empty audio")
    return out_path


def ffmpeg_get(url, out_path):
    """Stream audio from remote media; never load a large MP4 into Python RAM.

    Some corporate CDNs reject ffmpeg's direct requests. Fall back to a bounded,
    streamed download to disk, then transcode the local file.
    """
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("http(s)形式のメディアURLを指定してください。")
    ffmpeg_base = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
    ]
    encode_args = [
        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", "32k", str(out_path),
    ]
    is_hls = parsed.path.lower().endswith(".m3u8")
    if is_hls:
        try:
            return hls_parallel_get(url, out_path)
        except Exception:
            out_path.unlink(missing_ok=True)  # ffmpeg / yt-dlp below handle the rest
    direct = ffmpeg_base + [
        "-rw_timeout", "30000000", "-user_agent", UA,
        "-headers", f"Referer: {parsed.scheme}://{parsed.netloc}/\r\n",
        *(ffmpeg_hls_args() if is_hls else []),
        "-i", url,
    ] + encode_args
    try:
        subprocess.run(direct, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=1800)
        if out_path.exists() and out_path.stat().st_size > 0:
            return out_path
        raise RuntimeError("変換後の音声が空です")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as exc:
        # Show ffmpeg's own message, not the command line.
        stderr = getattr(exc, "stderr", None)
        stderr = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else (stderr or "")
        direct_error = (stderr.strip() or str(exc))[-600:]
        out_path.unlink(missing_ok=True)

    if is_hls:
        # A playlist is text: downloading it "as a video" can never work. yt-dlp's HLS downloader
        # handles fMP4 renditions and separate audio groups that ffmpeg sometimes cannot.
        try:
            path, _ = yt_dlp_generic_audio_get(url, out_path, referer=f"{parsed.scheme}://{parsed.netloc}/")
            return path
        except Exception as exc:
            raise RuntimeError(f"HLS（m3u8）から音声を取得できませんでした。ffmpeg: {direct_error}; yt-dlp: {str(exc)[-600:]}"
                               "\nURLに有効期限付きのトークンが含まれる場合は、ページを開き直して新しいURLを取得してください。") from exc

    # Fallback: stream to disk in small blocks, not requests.get(...).content.
    # Keep bounded to protect Streamlit Cloud's ephemeral disk.
    local_video = out_path.with_suffix(".source.mp4")
    limit = 1_000_000_000  # 1 GB max temporary download
    try:
        with requests.get(
            url, stream=True, timeout=(20, 90),
            headers={"User-Agent": UA, "Referer": f"{parsed.scheme}://{parsed.netloc}/",
                     "Accept": "*/*"},
        ) as response:
            response.raise_for_status()
            size_header = int(response.headers.get("Content-Length") or 0)
            if size_header > limit:
                raise RuntimeError("動画が1GBを超えます。Streamlit Cloudの容量制限を避けるため中断しました。")
            received = 0
            with local_video.open("wb") as f:
                for block in response.iter_content(chunk_size=1024 * 1024):
                    if not block:
                        continue
                    received += len(block)
                    if received > limit:
                        raise RuntimeError("動画が1GBを超えたため中断しました。")
                    f.write(block)
        subprocess.run(ffmpeg_base + ["-i", str(local_video)] + encode_args,
                       check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=1800)
        if not out_path.exists() or out_path.stat().st_size == 0:
            raise RuntimeError("音声の抽出結果が空です")
        return out_path
    except Exception as exc:
        raise RuntimeError(
            "MP4の音声抽出に失敗しました。"
            f"直接変換: {direct_error}; ストリーミング取得: {str(exc)[-600:]}"
        ) from exc
    finally:
        local_video.unlink(missing_ok=True)


def youtube_video_id(url):
    """11-char video ID from watch / live / shorts / embed / youtu.be URLs (with or without https://)."""
    from urllib.parse import parse_qs, unquote
    value = (url or "").strip()
    if value and not value.startswith(("http://", "https://")):
        value = "https://" + value
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    parts = [x for x in parsed.path.split("/") if x]
    candidates = []
    if host.endswith("youtu.be") and parts:
        candidates.append(parts[0])
    candidates += parse_qs(parsed.query).get("v", [])
    if len(parts) >= 2 and parts[0] in ("live", "shorts", "embed", "v", "e"):
        candidates.append(parts[1])
    # attribution_link?u=/watch%3Fv%3D... and other wrapped forms.
    match = re.search(r"(?:v=|/)([A-Za-z0-9_-]{11})(?=$|[?&#/])", unquote(value))
    if match:
        candidates.append(match.group(1))
    for candidate in candidates:
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate):
            return candidate
    raise ValueError(f"YouTubeの動画IDをURLから取得できませんでした: {url}")


def yt_dlp_audio_get(url, out_path):
    """YouTube: use supported JS runtime, EJS, bounded retries and diagnostics."""
    from youtube_runtime import youtube_js_args
    js_args, js_description = youtube_js_args()
    template = str(out_path.with_suffix('.%(ext)s'))
    # Normalize live / shorts / mobile URLs and remove tracking parameters.
    video_id = youtube_video_id(url)
    normalized_url = 'https://www.youtube.com/watch?v=' + video_id
    errors = []
    # Do not use format IDs or bypasses that depend on undocumented clients.
    for attempt in range(2):
        cmd = [sys.executable, '-m', 'yt_dlp', '--no-playlist',
               '--no-config', '--no-progress', '--socket-timeout', '25',
               '--retries', '2', '--fragment-retries', '2',
               '--extractor-retries', '2', '--no-part',
               *js_args, '-f', 'bestaudio/best', '-x',
               '--audio-format', 'mp3', '--audio-quality', '5',
               '-o', template, normalized_url]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            if p.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                return out_path
            message = (p.stderr or p.stdout or '音声が生成されませんでした')[-2000:]
            errors.append(message)
            if '403' in message or 'Sign in' in message or 'bot' in message.lower():
                # Retrying the same request will not fix IP/access restrictions.
                break
        except subprocess.TimeoutExpired:
            errors.append('YouTube音声取得が15分でタイムアウトしました')
        out_path.unlink(missing_ok=True)
    raise RuntimeError('YouTubeの音声取得に失敗しました。JS環境: '+js_description+'。\n'
                       +'\n'.join(errors[-2:])+'\n'
                       +'403が続く場合、Streamlit Cloudの共有IPに対するYouTube側の制限の可能性があります。'
                       +'JS環境だけでは解除できません。'
                       +'YouTubeはMac版（フォルダ内の start_mac.command をダブルクリック）で処理してください。')



def youtube_diagnostic(url):
    """Metadata-only yt-dlp probe: never downloads media or exposes signed URLs."""
    from youtube_runtime import youtube_js_args
    vid = youtube_video_id(url)
    target='https://www.youtube.com/watch?v='+vid
    js_args, js_description = youtube_js_args()
    version=subprocess.run([sys.executable,'-m','yt_dlp','--version'],capture_output=True,text=True,timeout=15).stdout.strip()
    cmd=[sys.executable,'-m','yt_dlp','--no-config','--no-playlist',
         '--skip-download','--no-warnings','--socket-timeout','20',
         '--retries','0','--fragment-retries','0',*js_args,
         '-J',target]
    try:
        result=subprocess.run(cmd,capture_output=True,text=True,timeout=100)
    except subprocess.TimeoutExpired:
        return {'yt_dlp':version,'js':js_description,'metadata_ok':False,
                'error':'動画情報取得が100秒でタイムアウトしました','formats':[]}
    # Do not surface complete stderr or URLs: can contain signed parameters.
    if result.returncode:
        err=(result.stderr or '')
        message=('HTTP 403 Forbidden' if '403' in err else
                 'ログインまたはbot確認が必要' if 'Sign in' in err or 'bot' in err.lower() else
                 '動画情報の取得に失敗')
        return {'yt_dlp':version,'js':js_description,'metadata_ok':False,
                'error':message,'formats':[]}
    try:
        import json
        info=json.loads(result.stdout)
        formats=[]
        for fmt in info.get('formats',[]):
            if fmt.get('acodec') in (None,'none'):
                continue
            formats.append({'format_id':str(fmt.get('format_id','')),
                            'ext':fmt.get('ext',''),
                            'audio_codec':fmt.get('acodec',''),
                            'protocol':fmt.get('protocol',''),
                            'bitrate_kbps':fmt.get('abr')})
        return {'yt_dlp':version,'js':js_description,'metadata_ok':True,
                'video_id':vid,'audio_format_count':len(formats),
                'formats':formats[:40]}
    except Exception:
        return {'yt_dlp':version,'js':js_description,'metadata_ok':False,
                'error':'動画情報の解析に失敗','formats':[]}


def transcode_uploaded_audio(upload, out_path):
    """Bounded, on-disk upload conversion; avoids the YouTube/yt-dlp network path."""
    suffix=Path(upload.name).suffix.lower()
    if suffix not in {'.mp3','.m4a','.wav','.mp4','.webm','.mov','.aac','.flac','.ogg'}:
        raise ValueError('未対応のファイル形式です')
    # A disk-backed temporary file keeps the peak Python heap small.
    source=out_path.parent/('uploaded_source'+suffix)
    max_size=1024*1024*1024
    try:
        with source.open('wb') as f:
            total=0
            upload.seek(0)
            while True:
                chunk=upload.read(1024*1024)
                if not chunk:break
                total+=len(chunk)
                if total>max_size:
                    raise ValueError('アップロードファイルが1GBを超えています')
                f.write(chunk)
        cmd=['ffmpeg','-nostdin','-y','-hide_banner','-loglevel','error',
             '-i',str(source),'-map','0:a:0','-vn','-ac','1','-ar','16000',
             '-c:a','libmp3lame','-b:a','32k',str(out_path)]
        result=subprocess.run(cmd,capture_output=True,text=True,timeout=1800)
        if result.returncode or not out_path.exists() or out_path.stat().st_size==0:
            raise RuntimeError('アップロード音声の変換に失敗: '+result.stderr[-500:])
        return out_path
    finally:
        source.unlink(missing_ok=True)

def vimeo_player_url(url):
    """vimeo.com/<id>[/<hash>] or ?h=<hash> -> https://player.vimeo.com/video/<id>[?h=<hash>]."""
    from urllib.parse import parse_qs
    parsed = urlparse(url)
    m = re.search(r"(?:^|/)(?:video/)?(\d{6,})(?:/([0-9a-f]{6,}))?(?:/|$)", parsed.path)
    if not m:
        return ""
    h = m.group(2) or (parse_qs(parsed.query).get("h") or [""])[0]
    return f"https://player.vimeo.com/video/{m.group(1)}" + (f"?h={h}" if h else "")


def vimeo_audio_get(url, out_path):
    """Vimeo専用。

    VimeoのDASH/range配信では、CDNのrange断片URLをffmpegへ直接渡すと
    `trun track id unknown / no tfhd` になることがある。
    そこで、まずyt-dlpのnative downloaderで断片をローカルへ完全取得・結合し、
    その完成済みローカルファイルだけをffmpegへ渡してMP3化する。
    """
    work = out_path.parent / "vimeo_download"
    work.mkdir(exist_ok=True)
    template = str(work / "source.%(ext)s")

    def yt_dlp_cmd(target, impersonate):
        return [
            sys.executable, "-m", "yt_dlp",
            "--no-playlist",
            *(["--impersonate", "chrome"] if impersonate else []),
            "--downloader", "http:native",
            "--downloader", "dash,m3u8:native",
            "--retries", "5",
            "--fragment-retries", "10",
            "--abort-on-unavailable-fragments",
            "-f", "bestaudio/worst",
            "-o", template,
            target,
        ]

    try:
        import curl_cffi  # noqa: F401
        can_impersonate = True
    except Exception:
        can_impersonate = False
    errors = []
    for target in [x for x in (vimeo_player_url(url), url) if x]:
        try:
            run(yt_dlp_cmd(target, can_impersonate))
            break
        except Exception as exc:
            errors.append(str(exc)[-400:])
            for leftover in work.iterdir():
                leftover.unlink(missing_ok=True)
    else:
        hint = "" if can_impersonate else "（curl_cffi が未インストールです。requirements.txt を更新してください）"
        raise RuntimeError("Vimeoから取得できませんでした" + hint + "：" + " / ".join(errors))

    # yt-dlpが作成した完成済みファイルのみを対象にする。
    files = [x for x in work.iterdir() if x.is_file() and not x.name.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("Vimeoのメディアをローカルへ取得できませんでした。")
    src = max(files, key=lambda x: x.stat().st_size)

    # CDN URLではなくローカルファイルをffmpegに入力するのが重要。
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", "64k", str(out_path),
    ])
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("Vimeo音声のMP3変換に失敗しました。")
    return out_path


def looks_like_m3u8_response(r):
    if r.status_code >= 400:
        return False
    ct = (r.headers.get("content-type") or "").lower()
    head = r.text[:200]
    return "mpegurl" in ct or head.lstrip().startswith("#EXTM3U")


def infer_m3u8_candidates_from_ts(ts_url):
    parsed = urlparse(ts_url)
    path = parsed.path
    directory, filename = path.rsplit("/", 1) if "/" in path else ("", path)
    names = [re.sub(r"\.ts$", ".m3u8", filename, flags=re.I)]
    stem = re.sub(r"\.ts$", "", filename, flags=re.I)
    bases = [stem]
    for pat in (r"_part\d+$", r"_seg(?:ment)?[_-]?\d+$", r"[_-]\d+$"):
        b = re.sub(pat, "", stem, flags=re.I)
        if b != stem:
            bases.append(b)
    for b in bases:
        names.extend([f"{b}.m3u8", f"{b}_playlist.m3u8", f"{b}_index.m3u8"])
    for b in list(bases):
        b2 = re.sub(r"_audio$", "", b, flags=re.I)
        if b2 != b:
            names.extend([f"{b2}.m3u8", f"{b2}_audio.m3u8"])
    out = []
    for name in names:
        new_path = (directory + "/" + name) if directory else name
        candidate = parsed._replace(path=new_path).geturl()
        if candidate not in out:
            out.append(candidate)
    return out


def find_parent_m3u8_from_ts(ts_url):
    headers = {"User-Agent": UA, "Referer": ts_url}
    for candidate in infer_m3u8_candidates_from_ts(ts_url):
        try:
            r = requests.get(candidate, headers=headers, timeout=8)
            if looks_like_m3u8_response(r):
                return candidate
        except requests.RequestException:
            pass
    return None


def ts_sequence_get(first_ts_url, out_path, progress_text=None):
    m = re.search(r"^(.*?)(\d+)(\.ts(?:\?.*)?)$", first_ts_url, re.I)
    if not m:
        raise RuntimeError("TS断片URLから連番パターンを判定できませんでした。m3u8 URLを貼ってください。")
    prefix, start_num, suffix = m.group(1), int(m.group(2)), m.group(3)
    headers = {"User-Agent": UA, "Referer": first_ts_url}
    combined = out_path.with_suffix(".combined.ts")
    count = 0
    misses = 0
    max_segments = 3000
    with open(combined, "wb") as wf:
        for n in range(start_num, start_num + max_segments):
            seg_url = f"{prefix}{n}{suffix}"
            try:
                r = requests.get(seg_url, headers=headers, timeout=15)
            except requests.RequestException:
                r = None
            if r is None or r.status_code >= 400 or not r.content:
                misses += 1
                if count > 0 and misses >= 2:
                    break
                continue
            misses = 0
            wf.write(r.content)
            count += 1
            if progress_text is not None:
                progress_text.caption(f"TS断片を取得中… {count} ファイル")
    if count == 0:
        raise RuntimeError("TS断片を1つも取得できませんでした。")
    ffmpeg_get(str(combined), out_path)
    try:
        combined.unlink()
    except OSError:
        pass
    return out_path, count


def is_irwebcasting(url):
    return "irwebcasting.com" in urlparse(url).netloc.lower()


def fetch_html(page_url, limit=5_000_000, timeout=20):
    """GET a page only if it is HTML/text, reading at most `limit` bytes.

    A media URL (e.g. a 900MB MP4) must never be pulled into memory just to look for metadata;
    that exhausted Streamlit Cloud's RAM and restarted the app."""
    with requests.get(page_url, headers={"User-Agent": UA}, timeout=timeout, stream=True) as r:
        r.raise_for_status()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if ctype and not any(t in ctype for t in ("html", "xml", "text", "json", "javascript", "mpegurl")):
            raise ValueError(f"HTMLではありません: {ctype}")
        data = b""
        for block in r.iter_content(256 * 1024):
            data += block
            if len(data) > limit:
                raise ValueError("ページが大きすぎます")
        r._content = data
        return r


def extract_irwebcasting_metadata(page_url):
    """Best-effort extraction of company / period / event date from IR Webcasting HTML."""
    r = fetch_html(page_url, timeout=25)
    soup = BeautifulSoup(r.text, "html.parser")
    text = "\n".join(x.strip() for x in soup.stripped_strings if x.strip())
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    company = ""
    period = ""
    event_date = ""
    # Company often appears first in the page title/body.
    if title:
        company = re.split(r"\s{2,}|\s+-\s+", title)[0].strip()
        company = re.sub(r"\s+(?:20\d{2}年|FY20\d{2}).*$", "", company).strip()
    if not company:
        for line in text.splitlines()[:10]:
            if any(k in line for k in ("株式会社", "Inc.", "Corporation", "Limited", "Ltd.")):
                company = line.strip(); break
    # Typical Japanese title: 2026年9月期 第3四半期 決算説明会
    m = re.search(r"(20\d{2}年\d{1,2}月期\s*(?:第?\s*[1-4１-４]四半期|通期|上期|下期)?)", text)
    if m:
        period = re.sub(r"\s+", " ", m.group(1)).strip()
    else:
        m = re.search(r"(FY\s*20\d{2}\s*(?:Q[1-4]|[1-4]Q)?)", text, re.I)
        if m: period = re.sub(r"\s+", " ", m.group(1)).strip()
    m = re.search(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", text)
    if m:
        event_date = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return {"company": company, "period": period, "date": event_date}


def _media_urls_from_text(text, base_url):
    text = (text or "").replace("\\/", "/")
    found = []
    # absolute and protocol-relative media URLs
    abs_re = re.compile(r'(?:(?:https?:)?//)[^\s"\'<>\\]+?\.(?:m3u8|mp3|m4a|aac|mp4|webm|mov)(?:\?[^\s"\'<>\\]*)?', re.I)
    for x in abs_re.findall(text):
        if x.startswith("//"):
            x = urlparse(base_url).scheme + ":" + x
        found.append(x.replace("&amp;", "&"))
    rel_re = re.compile(r'["\']([^"\']+\.(?:m3u8|mp3|m4a|aac|mp4|webm|mov)(?:\?[^"\']*)?)["\']', re.I)
    found += [urljoin(base_url, x.replace("&amp;", "&")) for x in rel_re.findall(text)]
    return found


def discover_irwebcasting_media(page_url):
    """IR Webcasting-specific discovery: HTML + referenced same-site JS/config files."""
    headers = {"User-Agent": UA, "Referer": page_url}
    r = requests.get(page_url, headers=headers, timeout=25)
    r.raise_for_status()
    html = r.text
    soup = BeautifulSoup(html, "html.parser")
    found = _media_urls_from_text(html, page_url)

    # Inspect inline scripts plus external JS/config files. Many IR Webcasting pages
    # keep the movie path in player configuration rather than a visible <video> tag.
    assets = []
    for tag in soup.find_all("script"):
        src = tag.get("src")
        if src:
            assets.append(urljoin(page_url, src))
        else:
            found += _media_urls_from_text(tag.get_text(" ", strip=False), page_url)
    for tag in soup.find_all(["iframe", "source", "video", "audio", "a"]):
        for attr in ("src", "href", "data-src", "data-url", "data-file", "data-movie"):
            v = tag.get(attr)
            if v:
                full = urljoin(page_url, v)
                if kind(full): found.append(full)
                elif "irwebcasting" in urlparse(full).netloc.lower(): assets.append(full)

    # Keep crawling deliberately shallow to avoid scraping the whole site.
    seen_assets = set()
    for asset in assets[:30]:
        if asset in seen_assets: continue
        seen_assets.add(asset)
        try:
            rr = requests.get(asset, headers=headers, timeout=12)
            if rr.status_code < 400 and len(rr.content) < 5_000_000:
                found += _media_urls_from_text(rr.text, asset)
        except requests.RequestException:
            pass

    unique=[]
    for x in found:
        if x not in unique: unique.append(x)
    def score(x):
        lx=x.lower()
        if ".m3u8" in lx: return 0
        if re.search(r"\.(mp3|m4a|aac)", lx): return 1
        return 2
    return sorted(unique, key=score)


def is_smartvision_url(url):
    """SmartVision IR / iVision系のプレイヤー・配信URLをbest-effort判定。"""
    host = urlparse(url).netloc.lower()
    low = url.lower()
    return (
        "ivision.ne.jp" in host
        or "smartvision" in low
        or "smart-vision" in low
    )


def extract_generic_ir_metadata(page_url):
    """一般的な日本企業IR動画ページから企業名・決算期をbest-effort抽出。"""
    try:
        r = fetch_html(page_url)
    except Exception:
        return {"company": "", "period": "", "date": ""}
    soup = BeautifulSoup(r.text, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    text = "\n".join(soup.stripped_strings)
    company = ""
    # title末尾のサイト名を落とす。完全自動化より誤入力回避を優先するbest-effort。
    if "サンリオ" in title or "サンリオ" in text[:3000]:
        company = "サンリオ"
    else:
        m = re.search(r"(?:株式会社\s*)?([^|｜\-]{2,40}(?:株式会社|Inc\.|Corporation|Ltd\.))", title)
        if m: company = m.group(1).strip()
    period = ""
    m = re.search(r"(20\d{2}年\s*\d{1,2}月期\s*(?:第?\s*[1-4１-４]四半期|通期|上期|下期)?)", text)
    if m: period = re.sub(r"\s+", " ", m.group(1)).strip()
    event_date = ""
    m = re.search(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", text)
    if m: event_date = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return {"company": company, "period": period, "date": event_date}


def discover_nested_player_media(page_url, max_depth=2):
    """SmartVisionのようなiframe/JS埋め込みプレイヤーを浅く再帰探索する。

    親IRページ -> iframe -> player HTML/config/JS -> m3u8/mp4/mp3 の順で探索。
    Cookie/session/DRMが必要な配信は対象外。
    """
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    queue = [(page_url, 0, page_url)]
    seen = set()
    media = []
    player_pages = []
    while queue and len(seen) < 40:
        current, depth, referer = queue.pop(0)
        if current in seen: continue
        seen.add(current)
        try:
            # Stream with a cap: an extensionless link may be a large video, which must not land in RAM.
            with session.get(current, headers={"Referer": referer}, timeout=15, stream=True) as rr:
                ctype=(rr.headers.get("content-type") or "").lower()
                if rr.status_code >= 400 or ctype.startswith(("video/", "audio/")):
                    if ctype.startswith(("video/", "audio/")) and rr.status_code < 400:
                        media.append(current)
                    continue
                body = b""
                for block in rr.iter_content(256 * 1024):
                    body += block
                    if len(body) > 6_000_000:
                        break
                if len(body) > 6_000_000:
                    continue
                rr._content = body
        except requests.RequestException:
            continue
        if "mpegurl" in ctype or rr.text.lstrip().startswith("#EXTM3U"):
            media.append(current); continue
        text=rr.text.replace("\\/", "/")
        media += _media_urls_from_text(text, current)
        if depth >= max_depth: continue
        soup=BeautifulSoup(text, "html.parser")
        links=[]
        for tag in soup.find_all(["iframe","script","source","video","audio"]):
            for attr in ("src","data-src","data-url","data-file","data-movie","data-player-url"):
                v=tag.get(attr)
                if not v: continue
                full=urljoin(current,v)
                if kind(full): media.append(full)
                elif full.startswith("http"):
                    links.append(full)
                    if tag.name == "iframe": player_pages.append(full)
        # JSON/config URLも拾う。SmartVision実装差分への保険。
        for v in re.findall(r'["\']([^"\']+\.(?:json|js)(?:\?[^"\']*)?)["\']', text, re.I):
            links.append(urljoin(current,v))
        for full in links[:25]:
            if full not in seen:
                queue.append((full, depth+1, current))
    unique=[]
    for x in media:
        if x not in unique: unique.append(x)
    def score(x):
        lx=x.lower()
        if ".m3u8" in lx: return 0
        if re.search(r"\.(mp3|m4a|aac)",lx): return 1
        return 2
    return sorted(unique,key=score), player_pages


def discover_media(page_url):
    if is_irwebcasting(page_url):
        special = discover_irwebcasting_media(page_url)
        if special:
            return special
    # SmartVision等のiframe埋め込みを先に再帰探索。
    nested, _player_pages = discover_nested_player_media(page_url, max_depth=2)
    if nested:
        return nested
    r = requests.get(page_url, headers={"User-Agent": UA}, timeout=25)
    r.raise_for_status()
    html = r.text.replace("\\/", "/")
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for tag in soup.find_all(["audio", "video", "source", "a", "iframe", "script"]):
        for attr in ("src", "href", "data-src", "data-url", "data-file", "data-media", "data-audio"):
            value = tag.get(attr)
            if value:
                full = urljoin(page_url, value)
                if kind(full):
                    found.append(full)
    absolute_re = re.compile(r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mp3|m4a|aac|mp4|webm)(?:\?[^\s"\'<>\\]*)?', re.I)
    found += [x.replace("&amp;", "&") for x in absolute_re.findall(html)]
    relative_re = re.compile(r'["\']([^"\']+\.(?:m3u8|mp3|m4a|aac|mp4|webm)(?:\?[^"\']*)?)["\']', re.I)
    found += [urljoin(page_url, x) for x in relative_re.findall(html)]
    unique = []
    for x in found:
        if x not in unique:
            unique.append(x)
    def score(x):
        lx = x.lower()
        if ".m3u8" in lx:
            return 0
        if re.search(r"\.(mp3|m4a|aac)", lx):
            return 1
        return 2
    return sorted(unique, key=score)


def get_duration_seconds(path):
    p = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    try:
        return float(p.stdout.strip())
    except Exception:
        return 0.0


def make_api_chunks(audio_path, out_dir, chunk_minutes=12):
    """Create small mono 16kHz MP3 chunks to keep API uploads and RAM usage modest."""
    pattern = str(out_dir / "chunk_%03d.mp3")
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
        "-f", "segment", "-segment_time", str(int(chunk_minutes * 60)),
        "-reset_timestamps", "1", pattern,
    ])
    chunks = sorted(out_dir.glob("chunk_*.mp3"))
    if not chunks:
        raise RuntimeError("API送信用の音声分割に失敗しました。")
    return chunks



def translate_to_japanese(transcript, api_key, model="gpt-4o-mini", usage_stats=None):
    """Translate the original transcript in bounded chunks, retaining order and formatting."""
    chunks = []
    remaining = transcript
    while remaining:
        if len(remaining) <= 8500:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, 8500)
        if split_at < 3500:
            split_at = 8500
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    translated = []
    for i, chunk in enumerate(chunks):
        last_error = None
        for attempt in range(3):
            try:
                response = requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "temperature": 0,
                        "messages": [
                            {"role": "system", "content": (
                                "Translate the provided earnings-call transcript into accurate, natural Japanese. "
                                "Do not summarize, omit, add or explain. Preserve all figures, company names, "
                                "speaker names, timestamps, paragraph breaks and metadata. "
                                "Translate each part faithfully. Output only the translated text."
                            )},
                            {"role": "user", "content": chunk},
                        ],
                    },
                    timeout=180,
                )
                if response.ok:
                    data = response.json()
                    translated.append(data["choices"][0]["message"]["content"])
                    if usage_stats is not None:
                        usage = data.get("usage", {})
                        usage_stats["input_tokens"] += int(usage.get("prompt_tokens", 0))
                        usage_stats["output_tokens"] += int(usage.get("completion_tokens", 0))
                    break
                last_error = f"翻訳API HTTP {response.status_code}: {response.text[:500]}"
            except Exception as e:
                last_error = str(e)
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
        else:
            raise RuntimeError(f"日本語訳の第{i+1}/{len(chunks)}部分で失敗: {last_error}")
    return "".join(translated)


def bundle_original_and_translation(original, translated, base_name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{base_name}_transcript.txt", original.encode("utf-8"))
        archive.writestr(f"Japanese_Translation_{base_name}_transcript.txt", translated.encode("utf-8"))
    return buf.getvalue()

def secret_api_key():
    try:
        return str(st.secrets.get("OPENAI_API_KEY", "") or "").strip()
    except Exception:
        return ""


def transcribe_api_chunk(path, api_key, model, language, prompt="", retries=3, usage_stats=None):
    headers = {"Authorization": f"Bearer {api_key}"}
    data = {"model": model, "response_format": "json"}
    if language != "auto":
        data["language"] = language
    if prompt.strip():
        data["prompt"] = prompt.strip()[:1000]

    last_error = None
    for attempt in range(retries):
        try:
            with open(path, "rb") as f:
                files = {"file": (path.name, f, "audio/mpeg")}
                r = requests.post(OPENAI_TRANSCRIBE_URL, headers=headers, data=data, files=files, timeout=900)
            if r.status_code == 200:
                payload = r.json()
                if usage_stats is not None:
                    usage = payload.get("usage", {})
                    if isinstance(usage, dict):
                        usage_stats["input_tokens"] += int(usage.get("input_tokens", 0))
                        usage_stats["output_tokens"] += int(usage.get("output_tokens", 0))
                        usage_stats["usage_reported"] = True
                return (payload.get("text") or "").strip()
            msg = r.text[-3000:]
            last_error = RuntimeError(f"OpenAI API {r.status_code}: {msg}")
            if r.status_code not in (408, 409, 429, 500, 502, 503, 504):
                break
        except requests.RequestException as e:
            last_error = e
        if attempt < retries - 1:
            time.sleep(2 ** attempt * 2)
    raise RuntimeError(str(last_error or "文字起こしAPIへの送信に失敗しました。"))


def fmt_time(seconds):
    seconds = int(max(0, seconds))
    return f"{seconds//3600:02d}:{(seconds%3600)//60:02d}:{seconds%60:02d}"


def transcribe_via_api(audio_path, api_key, model, language, timestamps, prompt, progress_bar, progress_text, usage_stats=None):
    duration = get_duration_seconds(audio_path)
    chunk_minutes = 12
    chunk_seconds = chunk_minutes * 60
    with tempfile.TemporaryDirectory() as cd:
        chunks = make_api_chunks(audio_path, Path(cd), chunk_minutes=chunk_minutes)
        lines = []
        for i, chunk in enumerate(chunks):
            start = i * chunk_seconds
            end = min(duration if duration > 0 else (i + 1) * chunk_seconds, (i + 1) * chunk_seconds)
            progress_text.caption(f"文字起こしAPIへ送信中… {i+1}/{len(chunks)}  |  {fmt_time(start)}〜{fmt_time(end)}")
            text = transcribe_api_chunk(chunk, api_key, model, language, prompt=prompt, usage_stats=usage_stats)
            if text:
                if timestamps:
                    lines.append(f"[{fmt_time(start)} - {fmt_time(end)}]\n{text}")
                else:
                    lines.append(text)
            progress_bar.progress(int(((i + 1) / len(chunks)) * 100))
        progress_text.caption(f"文字起こし 100%  |  API処理完了（{len(chunks)}分割）")
        return "\n\n".join(lines).strip() + "\n"


def safe_filename(text):
    text = (text or "").strip()
    text = re.sub(r'[\\/:*?"<>|]+', "_", text)
    text = re.sub(r"\s+", "_", text)
    return text[:80] or "untagged"


def media_last_modified(media_url):
    """Last-Modified of a direct media file: a hint for the call date (often absent for HLS)."""
    try:
        with requests.head(media_url, headers={"User-Agent": UA}, allow_redirects=True, timeout=(5, 10)) as r:
            return r.headers.get("Last-Modified", "")
    except requests.RequestException:
        return ""


def app_url():
    try:
        value = st.secrets.get("APP_URL", "")
    except Exception:
        value = ""
    return str(value or "https://irwebcasttranscriber-2ytgsid2pfpmajk8qrvqvv.streamlit.app")


def youtube_direct_ok():
    """YouTube blocks shared cloud servers (403); only fetch directly on a home Mac/PC."""
    import platform
    return platform.system() in ("Darwin", "Windows")


def youtube_info(video_url):
    """Title and channel via YouTube's public oEmbed endpoint (no media download). Cached per URL."""
    cache = st.session_state.setdefault("youtube_info_cache", {})
    if video_url in cache:
        return cache[video_url]
    info = {}
    try:
        r = requests.get("https://www.youtube.com/oembed",
                         params={"url": "https://www.youtube.com/watch?v=" + youtube_video_id(video_url),
                                 "format": "json"}, headers={"User-Agent": UA}, timeout=10)
        if r.ok:
            data = r.json()
            info = {"title": data.get("title", ""), "channel": data.get("author_name", "")}
    except Exception:
        pass
    cache[video_url] = info
    return info


import company_registry
from google_drive_integration import google_login_panel, ensure_google_auth

st.subheader("① 企業を選択")
google_login_panel()
companies = []
if st.session_state.get("google_drive_tokens"):
    try:
        companies = company_registry.load_companies()
    except Exception as exc:
        st.warning(f"企業マスター（スプレッドシート）を読み込めません: {exc}")
selected = None
if companies:
    labels = [company_registry.label(c) for c in companies]
    pending_url = str(st.session_state.get("webcast_url", "")).strip()
    yt = youtube_info(pending_url) if is_youtube(pending_url) else {}
    if is_logmi(pending_url):
        yt = {"title": logmi_article(pending_url).get("title", ""), "channel": ""}
    # Fill only when nothing is chosen yet, so a manual choice is never overwritten.
    if st.session_state.get("company_select") in (None, "（選択しない）"):
        guessed = company_registry.guess_company(companies, st.session_state.get("prefill_title", ""),
                                                 st.session_state.get("prefill_src", ""),
                                                 yt.get("title", ""), yt.get("channel", ""))
        if guessed:
            st.session_state["company_select"] = company_registry.label(guessed)
    choice = st.selectbox("企業（企業マスターから選択すると保存先・ノートを自動設定）",
                          ["（選択しない）"] + labels, key="company_select")
    if choice in labels:
        selected = companies[labels.index(choice)]
if selected:
    def _link(text, target):
        return f"[{text}]({target})" if target.startswith("http") else f"{text}: 未設定"
    st.markdown(" ／ ".join([_link("音声ページ", selected.get("audio_page", "")),
                             _link("保存先 Quarterly_Analysis", selected.get("transcript_folder", "")),
                             _link("05_決算分析ノート", selected.get("note_url", ""))]))
    ir_page = selected.get("audio_page") or selected.get("results_url") or ""
    if ir_page.startswith("http") and st.button("IRページから説明会の音声・Webcastを探す", key="find_webcast"):
        from ir_discovery import find_webcast_candidates
        try:
            st.session_state["webcast_candidates"] = (selected["row"], find_webcast_candidates(ir_page))
        except Exception as exc:
            st.session_state["webcast_candidates"] = (selected["row"], [])
            st.warning(f"自動探索できませんでした: {exc}")
    found = st.session_state.get("webcast_candidates")
    if found and found[0] == selected["row"]:
        if found[1]:
            options = [f"{c['text'][:90] or '(リンク文字なし)'} — {c['url']}" for c in found[1]]
            picked = st.radio("候補（新しい順）。Webcastページを選ぶと、中の音声を自動探索します。", options,
                              key="webcast_candidate_pick")
            if st.button("このURLを使う", key="use_webcast_candidate"):
                st.session_state["webcast_url"] = found[1][options.index(picked)]["url"]
        else:
            st.info("候補が見つかりませんでした。下のブックマークレットを使ってください。")

with st.expander("🔖 ブックマークレット：再生中のWebcastから音声URLを取得してこのアプリを開く"):
    st.markdown("1. ブラウザで新しいブックマークを作り、URL欄に下のコードを丸ごと貼り付けます（初回のみ）。\n"
                "2. 決算説明会のWebcastページを開いて**再生を開始**し、そのブックマークをクリックします。\n"
                "3. このアプリが開き、ページタイトルから企業を判定して、文字起こし → 日本語訳 → Drive保存 → "
                "05_決算分析ノート追記まで**自動で**進みます。企業を判定できない場合だけ、企業を選んで「文字起こし開始」を押します。\n\n"
                "※ コードには、このアプリ専用の合言葉が入っています（他人に共有しないでください）。"
                "古い版のブックマークを使っている場合は、URL欄をこのコードに貼り替えてください。")
    from ir_discovery import bookmarklet
    st.code(bookmarklet(app_url(), autostart_signature("bookmarklet:v1")), language="text")
    st.caption("NVIDIAやBroadcomのようにIRサイトがサーバーからのアクセスを拒否する場合でも、"
               "ご自身のブラウザ内で動くため取得できます。プレイヤーが別ドメインの枠内にある場合は、"
               "その枠を新しいタブで開いてから実行してください。")

st.subheader("② 音声・動画URL")
url = st.text_input("URL", key="webcast_url",
                    placeholder="YouTube / Vimeo / Q4 videoRecordingLink / .mp3 / .m3u8 / .ts / IR Webcasting 等").strip()

pasted_text = st.text_area(
    "書き起こしテキストを貼り付け（任意）", key="pasted_transcript", height=140,
    placeholder="logmiなどの書き起こしサイトの全文を貼ると、音声の代わりにこれを原文として要約・ノート追記まで進めます。").strip()
with st.expander("質疑応答などの追加の原文（任意）：本編は動画、質疑応答はファイル、のような場合",
                 expanded=bool(st.session_state.get("extra_source_file") or st.session_state.get("extra_source_text"))):
    st.caption("本編（上のURL・アップロード・貼り付け）の文字起こしの後ろに「# 質疑応答」としてつなげ、"
               "まとめて日本語訳・Drive保存・05_決算分析ノート追記まで進めます。日本語の部分は翻訳しません。")
    extra_file = st.file_uploader("質疑応答のファイル（PDF / TXT）", type=["pdf", "txt"], key="extra_source_file")
    extra_pasted = st.text_area("または質疑応答のテキストを貼り付け", key="extra_source_text", height=120).strip()
extra_text, extra_label = "", ""
if extra_file is not None:
    try:
        from merge_calls import read_source
        _, extra_text, _ = read_source(extra_file)
        extra_text, extra_label = extra_text.strip(), Path(extra_file.name).name
        st.caption(f"追加の原文：{extra_label}（{len(extra_text):,}文字）")
    except Exception as exc:
        st.error(f"質疑応答のファイルを読み込めません: {exc}")
if extra_pasted:
    extra_text = (extra_text + "\n\n" + extra_pasted).strip()
    extra_label = (extra_label + "＋" if extra_label else "") + "貼り付けテキスト"
article_meta = logmi_article(url) if is_logmi(url) else {}
if st.session_state.pop("awaiting_paste_notice", False) and not pasted_text:
    st.info("ブックマークレットが記事の全文をクリップボードにコピーしました。上の「書き起こしテキスト」欄に貼り付けて（⌘V）、"
            "「文字起こし開始」を押してください。")
elif article_meta and not pasted_text:
    st.caption(f"ログミーファイナンス：{article_meta.get('title', '')}")
    if article_meta.get("locked"):
        st.warning(f"この記事の後半（{len(article_meta['locked'])}区切り：{article_meta['locked'][0]} など）は会員限定で、"
                   "URLからは取り込めません。全文を使うには、logmiにログインした状態で記事を開き、ブックマークレットを押して、"
                   "コピーされた全文を上の欄に貼り付けてください。このまま進めると、公開部分だけで要約します。")
youtube_meta = youtube_info(url) if is_youtube(url) else {}
if is_youtube(url):
    if youtube_meta.get("title"):
        st.caption(f"YouTube動画：{youtube_meta['title']}（{youtube_meta.get('channel', '')}）")
    if not youtube_direct_ok():
        from urllib.parse import urlencode
        try:
            mac_app = str(st.secrets.get("MAC_APP_URL", "") or "http://127.0.0.1:8501")
        except Exception:
            mac_app = "http://127.0.0.1:8501"
        signature = autostart_signature(url)
        if signature:
            st.link_button("🖥️ Macで自動処理する（文字起こし → 日本語訳 → Drive保存 → ノート追記）",
                           mac_app.rstrip("/") + "/?" + urlencode({"media": url, "auto": signature}),
                           type="primary", use_container_width=True)
            st.caption("Mac版（ログイン時に自動起動）が開き、企業を自動判定できればそのまま最後まで処理します。"
                       "判定できない場合は企業を選んで「文字起こし開始」を押してください。")
        else:
            st.warning("Secretsの GOOGLE_OAUTH_STATE_SECRET（24文字以上）がないため、Mac自動処理ボタンを表示できません。")
        with st.expander("Macが使えない場合：音声ファイルを手動でアップロードする"):
            st.info("YouTubeはこのサーバーから直接取得できません（YouTube側が403でブロックします）。\n\n"
                    "1. Macで **download_youtube_mac.command** をダブルクリックし、このURLを貼ると、"
                    "音声MP3が「ダウンロード/YouTube音声」に保存されます（ほかの方法で保存した音声・動画ファイルでも可）。\n"
                    "2. 下の「**YouTube取得診断・ローカルファイル代替**」にそのファイルをアップロードします。\n"
                    "3. 「文字起こし開始」を押すと、文字起こし → 日本語訳 → Drive保存 → 決算分析ノート追記まで進みます。"
                    "このURLは参照元として記録し、動画タイトルは決算期の判定に使います。")

auto_meta = {"company":"", "period":"", "date":""}
if url.strip() and is_youtube(url):
    pass  # YouTube pages carry no IR metadata; the title above is used as a hint instead.
elif url.strip() and is_irwebcasting(url.strip()):
    try:
        auto_meta = extract_irwebcasting_metadata(url.strip())
        st.caption("IR Webcastingを検出：企業名・決算期・説明会日を自動取得します。")
    except Exception as e:
        st.caption(f"IR Webcastingのタグ自動取得に失敗しました（手入力は可能です）: {e}")
elif url.strip() and is_chotline(url.strip()) and not kind(url):
    try:
        _chot = chotline_media(url.strip())
        auto_meta = {"company": _chot["company"], "period": _chot["period"], "date": _chot["date"]}
        st.caption("Company Hotlineを検出：企業名・決算期・説明会日を自動取得しました（必要なら修正できます）。")
    except Exception as e:
        st.caption(f"Company Hotlineの情報を取得できませんでした（手入力は可能です）: {e}")
elif url.strip() and (kind(url) or q4_meeting_id(url) or is_q4_recording_link(url)):
    pass  # Direct media / Q4 replay: no HTML page to read (and never download the media here).
elif url.strip():
    # SmartVisionを含む一般IR動画ページでもタグをbest-effort取得。
    try:
        auto_meta = extract_generic_ir_metadata(url.strip())
        if any(auto_meta.values()):
            st.caption("IR動画ページから企業名・決算期などを自動取得しました（必要なら修正できます）。")
    except Exception:
        pass

st.subheader("決算説明会タグ")
m1, m2 = st.columns(2)
with m1:
    company = st.text_input("企業名", value=(selected or {}).get("company") or auto_meta.get("company", ""),
                            placeholder="例: NVIDIA / SK hynix / Palantir")
with m2:
    earnings_period = st.text_input("決算期", value=auto_meta.get("period", ""),
                                    placeholder="空欄なら文字起こしから自動判定（例: FY2027 Q2）")
m3, m4 = st.columns(2)
with m3:
    earnings_date = st.text_input("説明会日", value=auto_meta.get("date", ""),
                                  placeholder="空欄なら自動判定（例: 2026-08-26）")
with m4:
    event_type = st.selectbox("種別", ["決算説明会", "決算発表", "Investor Day", "その他"], index=0)

st.subheader("文字起こしAPI")
st.caption("APIキーはGitHubに書かず、Streamlit CloudのSecretsに OPENAI_API_KEY として保存するのがおすすめです。")
configured_key = secret_api_key()
api_key_input = st.text_input(
    "OpenAI API Key",
    type="password",
    placeholder="Secrets設定済みなら空欄でOK",
    help="この入力値はセッション内でのみ使います。GitHubへ保存しません。",
)
api_key = api_key_input.strip() or configured_key
if configured_key and not api_key_input.strip():
    st.success("Streamlit Secrets の OPENAI_API_KEY を使用します。")

c1, c2 = st.columns(2)
with c1:
    api_model = st.selectbox(
        "文字起こしモデル",
        ["gpt-4o-transcribe", "gpt-4o-mini-transcribe"],
        index=0,
        help="高精度なら gpt-4o-transcribe、軽量・低コスト寄りなら mini。",
    )
with c2:
    # Japanese companies and /ja/ URLs default to Japanese; everything else to English.
    japanese_call = ((selected or {}).get("country") == "日本"
                     or re.search(r"(?:^|[/_.-])ja(?:$|[/_.-])", urlparse(url).path.lower()) is not None
                     or is_logmi(url) or mostly_japanese(pasted_text))
    language = st.selectbox(
        "言語", ["en", "zh", "ko", "ja", "auto"], index=3 if japanese_call else 0,
        format_func=lambda x: {"en":"英語","zh":"中国語（標準中国語）","ko":"韓国語","ja":"日本語","auto":"自動判定"}[x],
    )

prompt = st.text_input(
    "固有名詞ヒント（任意）",
    placeholder="例: NVIDIA, Blackwell, CUDA, Jensen Huang",
    help="企業名・製品名などを入れると固有名詞認識の補助になります。",
)
timestamps = st.checkbox("タイムスタンプ（12分ごとのチャンク単位）", True)

with st.expander("環境チェック", expanded=False):
    st.write(f"Python: `{sys.version.split()[0]}`")
    st.write("ffmpeg:", "✅" if ffmpeg_available() else "❌")
    st.write("yt-dlp:", "✅" if yt_dlp_available() else "❌")
    st.write("API key:", "✅" if api_key else "❌")
    st.write("ローカルWhisper:", "使用しません")

if not ffmpeg_available():
    st.error("ffmpeg が見つかりません。Streamlit Cloudでは packages.txt に ffmpeg が必要です。")

translate_enabled = st.checkbox("原文と日本語訳を両方作成する（翻訳API料金が別途発生）", value=True)
st.subheader("Google DriveへGoogleドキュメントとして保存")
selected_key = str((selected or {}).get("row", "none"))
save_drive_enabled = st.checkbox(
    "文字起こし完了後、原文と日本語訳を指定フォルダに保存する",
    value=bool(selected), key="transcription_save_drive_" + selected_key
)
if save_drive_enabled:
    drive_folder_url = st.text_input(
        "保存先Google DriveフォルダのURL", value=(selected or {}).get("transcript_folder", ""),
        key="transcription_drive_folder_" + selected_key,
        placeholder="https://drive.google.com/drive/u/0/folders/..."
    )
    st.caption("原文と日本語訳を別々のGoogleドキュメントとして作成します。"
               "日本語訳はJapanese_Translation_を名前の先頭に付けます。")
else:
    drive_folder_url = ""
st.session_state["last_drive_folder"] = drive_folder_url
note_enabled = st.checkbox(
    "日本語訳から4,000字以上の要約を作成し、05_決算分析ノートの先頭に追記する",
    value=bool(selected and translate_enabled), disabled=not (selected and translate_enabled),
    key="note_enabled_" + selected_key,
    help="企業マスターで企業を選択し、日本語訳を有効にすると使えます。")
analysis_model = st.text_input("要約モデル", value="gpt-4.1", key="analysis_model",
                               help="長いスクリプトを一度に読めるモデルを指定してください。")


from automation import run_analysis_step


with st.expander("API料金設定（概算・USD）"):
    usd_jpy = st.number_input("USD/JPY", min_value=1.0, value=150.0, step=1.0)
    st.caption("下記は初期参考値です。利用中モデルの最新公式料金に合わせて変更してください。")
    transcribe_usd_min = st.number_input("文字起こし 1分あたり USD（概算）", min_value=0.0, value=0.006 if api_model == "gpt-4o-transcribe" else 0.003, step=0.001, format="%.4f")
    translation_in_per_m = st.number_input("翻訳 入力100万トークンあたり USD", min_value=0.0, value=0.15, step=0.05)
    translation_out_per_m = st.number_input("翻訳 出力100万トークンあたり USD", min_value=0.0, value=0.60, step=0.10)

if "cost_history" not in st.session_state:
    st.session_state.cost_history = []

def display_cost_history():
    if not st.session_state.cost_history:
        return
    st.subheader("今回のセッションのAPI費用履歴")
    st.dataframe(st.session_state.cost_history, use_container_width=True)
    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=list(st.session_state.cost_history[0].keys()))
    writer.writeheader()
    writer.writerows(st.session_state.cost_history)
    st.download_button("費用履歴をCSVでダウンロード", csv_buf.getvalue().encode("utf-8-sig"), "ir_transcriber_api_cost_history.csv", "text/csv")
    st.caption("履歴は現在のStreamlitセッション内のみ保存。サーバー再起動やセッション終了で消える場合があります。")


st.subheader("YouTube取得診断・ローカルファイル代替")
st.caption("403の切り分け用。動画情報のみ確認し、音声データは取得しません。署名付きURLやCookieは表示しません。")
if is_youtube(url) and st.button("YouTubeの音声形式を診断",key="youtube_diagnose"):
    try:
        report=youtube_diagnostic(url)
        st.session_state['youtube_last_diagnostic']=report
    except Exception as exc:
        st.error(f"診断できませんでした: {type(exc).__name__}")
if is_youtube(url) and st.session_state.get('youtube_last_diagnostic'):
    report=st.session_state['youtube_last_diagnostic']
    st.write('yt-dlp:',report.get('yt_dlp'),' / JS:',report.get('js'))
    if report.get('metadata_ok'):
        st.success(f"動画情報取得OK。音声形式 {report.get('audio_format_count',0)}件")
        st.dataframe(report.get('formats',[]),use_container_width=True)
        st.info('動画情報の取得に成功しても、メディア本体の403は別途発生することがあります。')
    else:
        st.warning(report.get('error','取得できませんでした'))
    import json
    st.download_button('診断結果JSONを保存',json.dumps(report,ensure_ascii=False,indent=2).encode('utf-8'),
                       file_name='youtube_diagnostic.json',mime='application/json')

uploaded_media=st.file_uploader(
    "音声・動画ファイルをアップロード（YouTubeの場合はこちら）",
    type=['mp3','m4a','wav','mp4','webm','mov','aac','flac','ogg'],
    key='transcription_media_upload',
    help='ご自身が利用権限を持つファイルをアップロードしてください。動画より音声のみ（MP3/M4A）の方が軽く確実です。')
if uploaded_media is not None:
    st.info('アップロードしたファイルを優先して文字起こしします。YouTubeへのアクセスは行いません。'
            + ('上のYouTube URLは参照元として記録します。' if is_youtube(url) else ''))

auto_run = False
if st.session_state.pop("autostart_requested", False):
    if url and api_key and (selected or not companies):
        auto_run = True
        st.info("Cloud版からの依頼により、自動で処理を開始しました。完了までこの画面を閉じないでください。")
    else:
        st.warning("企業を自動判定できませんでした。企業を選んで「文字起こし開始」を押してください。")

if st.button("文字起こし開始", type="primary", use_container_width=True) or auto_run:
    if not url.strip() and uploaded_media is None and not pasted_text and extra_text:
        pasted_text, extra_text, extra_label = extra_text, "", ""
    if not url.strip() and uploaded_media is None and not pasted_text:
        st.warning("URLを貼るか、音声・動画ファイルをアップロードするか、書き起こしテキストを貼り付けてください。")
        st.stop()
    if not api_key:
        st.error("OpenAI API Key が必要です。画面に入力するか、Streamlit Secrets に OPENAI_API_KEY を設定してください。")
        st.stop()
    if uploaded_media is None and is_youtube(url) and not youtube_direct_ok():
        st.warning("YouTubeは直接取得できないため、音声ファイルをダウンロードして"
                   "「YouTube取得診断・ローカルファイル代替」にアップロードしてから、もう一度押してください。")
        st.stop()
    if uploaded_media is None and (is_youtube(url) or is_vimeo(url)) and not yt_dlp_available():
        st.error("yt-dlp が見つかりません。requirements.txt を確認してください。")
        st.stop()

    transcribe_usage = {"input_tokens": 0, "output_tokens": 0, "usage_reported": False}
    translation_usage = {"input_tokens": 0, "output_tokens": 0}
    billed_audio_minutes = 0.0
    status = st.empty()
    t0 = time.time()
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            audio = td / "webcast.mp3"
            direct_caption_text = None
            translation_doc_url = ""
            q4_media = {}
            media_title = ""
            source_kind = kind(url)

            if pasted_text:
                direct_caption_text = pasted_text
                source = "貼り付けた書き起こしテキスト" + ("（ログミーファイナンス）" if is_logmi(url) else "")
            elif is_logmi(url) and article_meta.get("text"):
                direct_caption_text = article_meta["text"]
                source = "ログミーファイナンス（公開部分）" if article_meta.get("locked") else "ログミーファイナンス"
            elif uploaded_media is not None:
                status.info('アップロードされた音声・動画から音声抽出中…')
                audio=transcode_uploaded_audio(uploaded_media,audio)
                source='Uploaded media: '+Path(uploaded_media.name).name+(' (YouTube)' if is_youtube(url) else '')
            elif is_gridow_page(url):
                status.info("Gridowの埋め込みプレイヤーを解析中…（yt-dlp → iframe → HLS/MP4）")
                audio = gridow_audio_get(url, audio)
                source = "Gridow webcast"
            elif is_q4_recording_link(url):
                status.info("Q4録画リンクを解析中…（リダイレクト・動画形式を自動判定）")
                audio = q4_recording_audio_get(url, audio)
                source = "Q4 recording link"
            elif q4_meeting_id(url):
                status.info("Q4のイベントページを検出。録画（音声）の場所を取得中…")
                q4_media = q4_event_media(q4_meeting_id(url))
                st.caption(f"録画: {q4_media['url']}")
                minutes = round((q4_media.get("duration_seconds") or 0) / 60)
                status.info(f"Q4の録画（約{minutes}分）から音声取得中…録画の長さの4分の1程度の時間がかかります。")
                audio = q4_replay_audio_get(q4_media["url"], audio)
                source = "Q4 event replay"
            elif is_caption_m3u8(url):
                status.info("字幕ファイルを検出。字幕は使わず、対応する音声・動画を探しています…")
                q4_media = media_for_caption_url(url, st.session_state.get("prefill_src", ""))
                st.caption(f"音声・動画: {q4_media['url']}")
                audio = q4_replay_audio_get(q4_media["url"], audio)
                source = "Captions URL → " + ("Q4 event replay" if q4_media["recording_started_at"] else "HLS")
            elif is_registration_webcast(url):
                status.empty()
                st.warning(REGISTRATION_WEBCAST_HELP)
                st.stop()
            elif is_chotline(url):
                status.info("Company Hotlineの説明会を検出。音声の場所を取得中…")
                chot = chotline_media(url)
                media_title = chot["title"]
                if len(chot["text"]) > 2000:
                    # A published script beats speech recognition.
                    direct_caption_text = chot["text"]
                    source = "Company Hotline（掲載の書き起こし）"
                else:
                    st.caption(f"{chot['title']}：{chot['url']}")
                    status.info("Company Hotlineから音声取得中…")
                    audio = ffmpeg_get(chot["url"], audio)
                    source = "Company Hotline"
            elif is_youtube(url):
                status.info("YouTubeから音声取得中…")
                audio = yt_dlp_audio_get(url, audio)
                source = "YouTube"
            elif is_vimeo(url):
                status.info("Vimeoから音声取得中…（断片をローカル結合してからMP3化）")
                try:
                    audio = vimeo_audio_get(url, audio)
                except Exception as e:
                    raise RuntimeError(
                        "Vimeoから音声を取得できませんでした。公開動画なら通常は取得できますが、"
                        "ログイン必須・パスワード付き・埋め込み先限定の動画ではCookie等が必要な場合があります。\n"
                        + str(e)
                    )
                source = "Vimeo"
            elif source_kind == "ts":
                status.info("TS断片URLを検出。親のM3U8を探索中…")
                parent = find_parent_m3u8_from_ts(url)
                if parent:
                    st.success("親のM3U8を自動検出しました。")
                    st.code(parent)
                    status.info("M3U8から音声取得中…")
                    audio = ffmpeg_get(parent, audio)
                    source = "TS → M3U8"
                else:
                    status.info("親M3U8が見つからないため、TS連番を直接取得して結合します…")
                    ts_progress = st.empty()
                    audio, seg_count = ts_sequence_get(url, audio, progress_text=ts_progress)
                    ts_progress.caption(f"TS断片の取得完了: {seg_count} ファイル")
                    source = f"TS連番 ({seg_count} segments)"
            elif source_kind:
                status.info("音声取得中…")
                audio = ffmpeg_get(url, audio)
                source = source_kind.upper()
            else:
                status.info("IR Webcasting / SmartVision / IRページ内の音声URLを探索中…")
                candidates = []
                published = page_transcript(url)
                jstream = [] if published else jstream_videos(url)
                brightcove = "" if (published or jstream) else brightcove_player_url(url)
                if published:
                    # An official transcript on the page beats speech recognition: no audio, no transcription cost.
                    direct_caption_text = published
                    source = "IRページ掲載の公式書き起こし"
                    st.caption(f"IRページに書き起こし全文（{len(published):,}文字）が掲載されているため、音声ではなくこれを原文に使います。")
                elif jstream and yt_dlp_available():
                    video = jstream[0]
                    status.info(f"J-Streamの動画を検出：{video['title']}。音声を取得中…")
                    if len(jstream) > 1:
                        st.caption(f"ページには動画が{len(jstream)}本あり、一番上の「{video['title']}」を使います。"
                                   "別の動画を使う場合は、その動画を再生してブックマークレットを押してください。")
                    audio, media_title = yt_dlp_generic_audio_get(video["jstream"], audio, referer=url)
                    media_title = media_title or video["title"]
                    source = "J-Stream"
                    if video.get("qa_pdf") and not extra_text:
                        # The Q&A is often a PDF listed next to the video: attach it as the Q&A part.
                        try:
                            import fitz
                            from pdf_pipeline import fetch_pdf
                            qa_data, qa_name = fetch_pdf(video["qa_pdf"])
                            with fitz.open(stream=qa_data, filetype="pdf") as qa_doc:
                                extra_text = "\n\n".join(page.get_text("text", sort=True).strip() for page in qa_doc).strip()
                            extra_label = qa_name
                            st.caption(f"動画の隣にある質疑応答のPDF（{qa_name}）も取り込みます。")
                        except Exception as exc:
                            st.caption(f"質疑応答のPDFを取り込めませんでした（動画だけで進めます）: {exc}")
                elif brightcove and yt_dlp_available():
                    status.info("Brightcoveの動画を検出。音声のみを取得中…")
                    audio, media_title = yt_dlp_generic_audio_get(brightcove, audio, referer=url)
                    source = "Brightcove"
                else:
                    nested_candidates, player_pages = discover_nested_player_media(url, max_depth=2)
                    candidates = nested_candidates or discover_media(url)
                if not published and not jstream and not brightcove and not candidates and yt_dlp_available():
                    # yt-dlp knows many embedded players: try the page itself, then real player iframes.
                    players = [p for p in player_pages if not any(x in p.lower() for x in NOT_PLAYERS)]
                    last_player_error = None
                    for target in [url] + players[:5]:
                        try:
                            status.info("埋め込みプレイヤーをyt-dlpで解析中…")
                            audio, media_title = yt_dlp_generic_audio_get(target, audio, referer=url)
                            source = "埋め込みプレイヤー → yt-dlp"
                            break
                        except Exception as e:
                            last_player_error = e
                    else:
                        st.error("IRページから音声・動画を自動検出できませんでした。")
                        if last_player_error:
                            st.code(str(last_player_error)[-1200:])
                        st.info("プレイヤーで再生を開始してから、ブックマークレットで音声URLを取得してください。"
                                "サイトがこのサーバーからのアクセスを拒否している場合は、Mac版で処理してください。")
                        st.stop()
                elif not published and not jstream and not brightcove and not candidates:
                    st.error("自動検出できませんでした。JavaScript / Cookie / 認証型の可能性があります。")
                    st.info("この場合だけDevToolsのNetworkから m3u8 / mp3 / mp4 / ts を取得して貼ってください。")
                    st.stop()
                if candidates:
                    with st.expander("検出したメディアURL"):
                        for x in candidates[:20]:
                            st.code(x)
                    last_error = None
                    for x in candidates[:10]:
                        try:
                            audio = ffmpeg_get(x, audio)
                            source = "IRページ → " + (kind(x) or "media").upper()
                            break
                        except Exception as e:
                            last_error = e
                    else:
                        raise RuntimeError("候補は見つかりましたが音声取得に失敗しました。\n" + str(last_error))

            if direct_caption_text is not None:
                text = direct_caption_text
                status.info(f"{source}: 原文テキストの取得完了。音声文字起こしAPIは使用していません。")
            else:
                duration = get_duration_seconds(audio)
                billed_audio_minutes = max(0.0, duration / 60)
                status.info(f"{source}: 音声取得完了（約{duration/60:.1f}分）。外部APIで文字起こし中…")
                progress_text = st.empty()
                progress_bar = st.progress(0)
                text = transcribe_via_api(
                    audio, api_key, api_model, language, timestamps, prompt,
                    progress_bar=progress_bar, progress_text=progress_text, usage_stats=transcribe_usage,
                )

            main_text = text
            extra_heading = f"\n\n# 質疑応答（追加の原文：{extra_label}）\n\n" if extra_text else ""
            if extra_text:
                text = main_text.rstrip() + extra_heading + extra_text + "\n"
                st.caption(f"本編（{len(main_text):,}文字）の後ろに、質疑応答（{len(extra_text):,}文字）をつなげました。")

            if not earnings_period.strip() or not earnings_date.strip():
                status.info("決算期・説明会日をスクリプトから判定中…")
                hints = "\n".join(x for x in [
                    f"URL: {url}", f"Page title: {st.session_state.get('prefill_title', '')}",
                    f"Webcast page: {st.session_state.get('prefill_src', '')}",
                    f"Recording started (UTC): {q4_media.get('recording_started_at', '')}",
                    f"Video title: {media_title}",
                    f"Article title: {article_meta.get('title', '')}",
                    f"Article description: {article_meta.get('description', '')}",
                    f"YouTube title: {youtube_meta.get('title', '')} / channel: {youtube_meta.get('channel', '')}"
                    if youtube_meta.get("title") else "YouTube title: ",
                    f"Media Last-Modified: {media_last_modified(url) if url.strip() and not is_youtube(url) else ''}",
                    f"Uploaded file: {uploaded_media.name if uploaded_media is not None else ''}"]
                    if not x.endswith(": "))
                try:
                    from analysis_note import extract_call_metadata
                    detected = extract_call_metadata(api_key, "gpt-4.1-mini", company.strip(), text, hints)
                    earnings_period = earnings_period.strip() or detected["fiscal_period"]
                    earnings_date = earnings_date.strip() or detected["event_date"]
                    st.caption(f"自動判定: 決算期 {detected['fiscal_period'] or '不明'} ／ 説明会日 "
                               f"{detected['event_date'] or '不明'}（根拠: {detected['evidence'][:200]}）")
                except Exception as exc:
                    st.warning(f"決算期・説明会日の自動判定に失敗しました: {exc}")

            tags = []
            if company.strip(): tags.append(f"企業名: {company.strip()}")
            if earnings_period.strip(): tags.append(f"決算期: {earnings_period.strip()}")
            if earnings_date.strip(): tags.append(f"説明会日: {earnings_date.strip()}")
            if event_type: tags.append(f"種別: {event_type}")
            tags.append(f"URL: {url}")
            tags.append(f"Transcription model: {api_model}" if direct_caption_text is None else f"Transcript source: {source}")
            if extra_text: tags.append(f"Q&A source: {extra_label}")
            metadata = "# IR Webcast Metadata\n" + "\n".join(f"- {x}" for x in tags)
            transcript_with_tags = metadata + "\n\n# Transcript\n" + text

            company_part = safe_filename(company)
            period_part = safe_filename(earnings_period)
            base_name = f"{company_part}_{period_part}"
            if earnings_date.strip():
                base_name += f"_{safe_filename(earnings_date)}"

            elapsed = (time.time() - t0) / 60
            status.success(f"完了（{elapsed:.1f}分）")
            st.subheader("タグ")
            tag_cols = st.columns(2)
            with tag_cols[0]:
                st.write(f"**企業名:** {company.strip() or '未設定'}")
                st.write(f"**決算期:** {earnings_period.strip() or '未設定'}")
            with tag_cols[1]:
                st.write(f"**説明会日:** {earnings_date.strip() or '未設定'}")
                st.write(f"**種別:** {event_type}")

            st.text_area("Transcript", transcript_with_tags, height=450)
            if translate_enabled:
                status.info("日本語訳を作成中…")
                # Keep metadata deterministic: copy field values from the source verbatim.
                # Translate only the transcript body so the model cannot omit or alter tags.
                # Main part and Q&A part are judged separately (e.g. English video + Japanese Q&A file).
                parts = [("本編", "", main_text, language == "ja" or mostly_japanese(main_text))]
                if extra_text:
                    parts.append(("質疑応答", extra_heading, extra_text, mostly_japanese(extra_text)))
                translated_body = ""
                for name, heading, part, is_japanese in parts:
                    translated_body += heading + (part if is_japanese else
                                                  translate_to_japanese(part, api_key, usage_stats=translation_usage))
                kept = [name for name, _, _, is_japanese in parts if is_japanese]
                if kept:
                    # Already Japanese: keep it as the Japanese text instead of paying to "translate" it.
                    st.caption(f"日本語の部分（{'・'.join(kept)}）は翻訳APIを使わず、そのまま日本語版に入れました。")
                japanese_metadata = "# IR Webcast メタデータ\n" + "\n".join(
                    "- " + line.replace("Transcription model:", "文字起こしモデル:")
                               .replace("Transcript source:", "原文取得元:")
                    for line in [t.replace("Q&A source:", "質疑応答の原文:") for t in tags]
                )
                japanese_translation = japanese_metadata + "\n\n# 日本語訳\n" + translated_body
                st.text_area("日本語訳", japanese_translation, height=450)
                zip_bytes = bundle_original_and_translation(transcript_with_tags, japanese_translation, base_name)
                st.download_button(
                    "原文＋日本語訳をまとめてダウンロード（ZIP）",
                    zip_bytes,
                    f"{base_name}_Original_and_Japanese_Translation.zip",
                    "application/zip",
                    use_container_width=True,
                    type="primary",
                )
            if save_drive_enabled:
                st.session_state["pending_drive_transcript"] = {
                    "original": transcript_with_tags,
                    "translated": japanese_translation if translate_enabled else None,
                    "original_name": f"{base_name}_transcript.txt",
                    "translated_name": f"Japanese_Translation_{base_name}_transcript.txt",
                    "source_url": url,
                    "created_at": time.time(),
                }
                st.info("文字起こし・翻訳が完了しました。Google Driveへの自動保存を実行します。")
                try:
                    from google_drive_integration import parse_folder_id, upload_as_google_doc, existing_google_doc
                    folder_id=parse_folder_id(drive_folder_url)
                    if not ensure_google_auth():
                        raise RuntimeError("Googleアカウントでログインしてください。")
                    docs_to_save=[(f"{base_name}_transcript.txt",transcript_with_tags)]
                    if translate_enabled:
                        docs_to_save.append((f"Japanese_Translation_{base_name}_transcript.txt",japanese_translation))
                    for doc_filename,doc_text in docs_to_save:
                        doc_title=doc_filename[:-4]
                        doc=existing_google_doc(folder_id,doc_title)
                        if not doc:
                            doc=upload_as_google_doc(folder_id,doc_filename,doc_text)
                        st.success(f"Google Drive保存完了: {doc_title}")
                        st.markdown(f"[Googleドキュメントを開く](https://docs.google.com/document/d/{doc['id']}/edit)")
                        if doc_title.startswith("Japanese_Translation_"):
                            translation_doc_url = f"https://docs.google.com/document/d/{doc['id']}/edit"
                except Exception as drive_exc:
                    st.warning(f"自動保存できませんでした: {drive_exc}。下部から再試行できます。")
            if note_enabled and translate_enabled and selected:
                st.session_state["pending_analysis"] = {
                    "company": selected["company"], "company_row": selected,
                    "period": earnings_period.strip(), "date": earnings_date.strip(),
                    "translated": japanese_translation, "model": analysis_model,
                    "script_url": translation_doc_url,
                }
                try:
                    run_analysis_step(st.session_state["pending_analysis"], api_key)
                except Exception as note_exc:
                    st.warning(f"決算分析ノートへの追記に失敗しました: {note_exc}。下部から再試行できます。")
            transcription_cost = billed_audio_minutes * transcribe_usd_min
            translation_cost = (
                translation_usage["input_tokens"] * translation_in_per_m
                + translation_usage["output_tokens"] * translation_out_per_m
            ) / 1_000_000
            total_cost = transcription_cost + translation_cost
            st.subheader("API費用（推定）")
            st.metric("今回の推定合計", f"¥{total_cost * usd_jpy:,.2f}", f"${total_cost:.4f}", delta_color="off")
            st.write(f"文字起こし（音声{billed_audio_minutes:.1f}分）: ${transcription_cost:.4f} / 約¥{transcription_cost*usd_jpy:.2f}")
            st.write(f"日本語翻訳（入力{translation_usage['input_tokens']:,} / 出力{translation_usage['output_tokens']:,} tokens）: ${translation_cost:.4f} / 約¥{translation_cost*usd_jpy:.2f}")
            st.caption("翻訳トークン数はAPI応答のusage実測値。文字起こし料金は音声分数×設定単価の概算で、実際の請求額ではありません。")
            st.session_state.cost_history.append({
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "company": company.strip(), "period": earnings_period.strip(),
                "source_url": url, "transcription_model": api_model,
                "audio_minutes": round(billed_audio_minutes, 3),
                "transcription_input_tokens_reported": transcribe_usage["input_tokens"],
                "transcription_output_tokens_reported": transcribe_usage["output_tokens"],
                "translation_input_tokens": translation_usage["input_tokens"],
                "translation_output_tokens": translation_usage["output_tokens"],
                "transcription_usd_estimate": round(transcription_cost, 6),
                "translation_usd_estimate": round(translation_cost, 6),
                "total_usd_estimate": round(total_cost, 6),
                "usd_jpy": usd_jpy,
                "total_jpy_estimate": round(total_cost * usd_jpy, 2),
            })
            display_cost_history()
            st.download_button(
                "TXTをダウンロード", transcript_with_tags.encode("utf-8"),
                f"{base_name}_transcript.txt", "text/plain", use_container_width=True,
            )
            if direct_caption_text is None and audio.exists():
                if audio.stat().st_size <= 25 * 1024 * 1024:
                    with open(audio, "rb") as af:
                        st.download_button("MP3もダウンロード", af.read(),
                                           f"{base_name}.mp3", "audio/mpeg", use_container_width=True)
                else:
                    st.caption("MP3が25MBを超えるため、Streamlitのメモリ保護のためダウンロード表示を省略しました。")
            elif direct_caption_text is not None:
                st.caption("音声ではなく既存の原文テキストを使ったため、MP3はありません。")
    except Exception as e:
        st.error("処理に失敗しました。")
        st.code(str(e))

# Render outside the transcription button so a Streamlit rerun never starts
# another paid transcription just to upload previously generated results.
if st.session_state.get("pending_drive_transcript"):
    result=st.session_state["pending_drive_transcript"]
    st.divider()
    st.subheader("Google Driveにアップロード")
    st.write("原文:",result["original_name"])
    if result["translated"] is not None:
        st.write("日本語訳:",result["translated_name"])
    else:
        st.warning("日本語訳は未生成です。原文のみ保存します。")
    from google_drive_integration import parse_folder_id, upload_as_google_doc, existing_google_doc
    folder_for_upload=st.text_input("保存先フォルダURL",value=st.session_state.get("last_drive_folder",""),
                                    key="transcription_upload_folder")
    if st.button("Google Driveにアップロード",type="primary",key="upload_transcripts_drive"):
        try:
            folder_id=parse_folder_id(folder_for_upload)
            if not ensure_google_auth():
                raise RuntimeError("先にGoogleアカウントでログインしてください。")
            items=[(result["original_name"],result["original"])]
            if result["translated"] is not None:
                items.append((result["translated_name"],result["translated"]))
            for filename,content in items:
                title=filename[:-4] if filename.endswith(".txt") else filename
                existing=existing_google_doc(folder_id,title)
                if existing:
                    doc=existing
                    st.info(f"同名のGoogleドキュメントがあるためスキップ: {title}")
                else:
                    doc=upload_as_google_doc(folder_id,filename,content)
                doc_id=doc["id"]
                st.success(f"保存済み: {title}")
                st.markdown(f"[Googleドキュメントを開く](https://docs.google.com/document/d/{doc_id}/edit)")
        except Exception as exc:
            st.error(f"アップロードに失敗しました: {exc}")
    st.caption("アップロードに失敗しても翻訳を再実行する必要はありません。"
               "この画面の結果から再試行できます。同名のGoogleドキュメントは再作成しません。")

if st.session_state.get("pending_analysis") and not st.session_state["pending_analysis"].get("done"):
    job = st.session_state["pending_analysis"]
    st.divider()
    st.subheader("05_決算分析ノートへの追記（再試行）")
    st.caption("翻訳済みの結果を使うので、文字起こし・翻訳はやり直しません。要約が作成済みなら要約も再利用します。")
    r1, r2 = st.columns(2)
    with r1:
        job["period"] = st.text_input("決算期", value=job.get("period", ""), key="retry_period")
    with r2:
        job["date"] = st.text_input("説明会日（YYYY-MM-DD）", value=job.get("date", ""), key="retry_date")
    job["script_url"] = st.text_input("参照スクリプトURL（Japanese_TranslationのGoogleドキュメント）",
                                      value=job.get("script_url", ""), key="retry_script_url")
    if st.button("要約・ノート追記を再試行", type="primary", key="retry_analysis"):
        try:
            run_analysis_step(job, api_key)
        except Exception as exc:
            st.error(f"追記に失敗しました: {exc}")

with st.expander("対応機能"):
    st.markdown("""
- **SmartVision IR / iframe埋め込み**を追加。親IRページ→iframe→プレイヤーHTML/JS/設定→m3u8/mp4/mp3を浅く再帰探索します。
- **IR Webcasting (`irwebcasting.com`) 専用解析**も継続。
- IR Webcastingでは **企業名・決算期・説明会日を自動入力**します。
- Streamlit Cloud上では **Whisperモデルを一切ロードしません**。
- 取得した音声を12分ごとの軽量MP3に分割し、1本ずつ文字起こしAPIへ送信します。
- そのため、v8/v9で問題になったローカルWhisperのRAM使用量を大幅に減らせます。
- `.ts` は親M3U8の自動探索 → 見つからなければ連番TS結合を試します。
- タイムスタンプはAPI版では **12分チャンク単位** です。
- APIキーはGitHubへコミットしないでください。Streamlit CloudのSecrets利用を推奨します。
""")
