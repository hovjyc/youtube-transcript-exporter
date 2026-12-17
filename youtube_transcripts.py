#!/usr/bin/env python3
"""Export YouTube channel/video captions to chronological Markdown."""

from __future__ import annotations

import argparse
import html
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

try:
    import yt_dlp
except ImportError:
    print("Dépendance manquante. Installez-la avec : python -m pip install -r requirements.txt", file=sys.stderr)
    raise SystemExit(2)

# Windows consoles may use legacy code pages that cannot print emoji in titles.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(errors="replace")


def clean_text(value: str) -> str:
    value = html.unescape(value).replace("\\N", "\n")
    value = re.sub(r"<\d{2}:\d{2}:\d{2}[.,]\d{3}>", "", value)
    value = re.sub(r"<[^>]+>", "", value)
    value = re.sub(r"\{\\[^}]+}", "", value)
    return re.sub(r"\s+", " ", value).strip()


def timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_vtt(path: Path) -> list[tuple[float, str]]:
    """Parse VTT cues, removing repeated rolling-caption words and lines."""
    content = path.read_text(encoding="utf-8-sig", errors="replace")
    cues: list[tuple[float, str]] = []
    for block in re.split(r"\n\s*\n", content):
        lines = block.splitlines()
        timing = next((line for line in lines if "-->" in line), None)
        if not timing:
            continue
        start_text = timing.split("-->", 1)[0].strip()
        parts = start_text.replace(",", ".").split(":")
        try:
            start = sum(float(p) * factor for p, factor in zip(reversed(parts), (1, 60, 3600)))
        except ValueError:
            continue
        text = clean_text(" ".join(lines[lines.index(timing) + 1 :]))
        if text:
            cues.append((start, text))

    result: list[tuple[float, str]] = []
    previous = ""
    for start, text in cues:
        if text == previous:
            continue
        # Auto captions often repeat a rolling prefix in the next cue.
        old, new = previous.split(), text.split()
        overlap = 0
        for size in range(min(len(old), len(new)), 0, -1):
            if [x.casefold() for x in old[-size:]] == [x.casefold() for x in new[:size]]:
                overlap = size
                break
        remainder = " ".join(new[overlap:]).strip()
        if remainder:
            result.append((start, remainder))
        previous = text
    return result


def date_label(info: dict[str, Any]) -> str:
    value = info.get("upload_date")
    if value and re.fullmatch(r"\d{8}", value):
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return "Date inconnue"


def video_url(info: dict[str, Any]) -> str:
    return info.get("webpage_url") or f"https://www.youtube.com/watch?v={info.get('id', '')}"


def parse_date(value: str) -> date:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError("Entrez la date au format JJ/MM/AAAA ou AAAA-MM-JJ.")


def publication_date(info: dict[str, Any]) -> date | None:
    for key in ("upload_date", "release_date"):
        value = info.get(key)
        if value:
            try:
                return datetime.strptime(str(value), "%Y%m%d").date()
            except ValueError:
                try:
                    return date.fromisoformat(str(value)[:10])
                except ValueError:
                    pass
    timestamp_value = info.get("release_timestamp") or info.get("timestamp")
    if timestamp_value:
        try:
            return datetime.fromtimestamp(float(timestamp_value), tz=timezone.utc).date()
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    return None


def enrich_missing_dates(entries: list[dict[str, Any]], cookies: Path | None, pause: float,
                         cutoff: date | None = None, newest_first: bool = False) -> list[dict[str, Any]]:
    """Resolve dates as needed; stop at the date boundary in newest-first channel listings."""
    missing_count = sum(publication_date(entry) is None for entry in entries)
    if not missing_count:
        return entries
    if cutoff and newest_first:
        print(f"Liste parcourue du plus récent au plus ancien; arrêt au premier résultat antérieur au {cutoff.strftime('%d/%m/%Y')}.")
    else:
        print(f"Dates absentes : vérification des métadonnées au fil du parcours ({missing_count} à vérifier au maximum).")
    opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True}
    if cookies:
        opts["cookiefile"] = str(cookies)
    inspected: list[dict[str, Any]] = []
    checked = 0
    with yt_dlp.YoutubeDL(opts) as ydl:
        for entry in entries:
            published = publication_date(entry)
            needs_lookup = published is None
            if needs_lookup:
                checked += 1
                print(f"[métadonnées consultées : {checked}] {entry.get('title') or entry.get('id')}", flush=True)
                url = entry.get("url") or video_url(entry)
                if not str(url).startswith("http"):
                    url = f"https://www.youtube.com/watch?v={entry.get('id')}"
                try:
                    info = ydl.extract_info(url, download=False) or {}
                    published = publication_date(info)
                    if published:
                        entry["upload_date"] = published.strftime("%Y%m%d")
                except Exception:
                    pass
            inspected.append(entry)
            if cutoff and newest_first and published and published < cutoff:
                break
            if pause > 0 and needs_lookup:
                time.sleep(pause)
    return inspected


def select_entries(entries: list[dict[str, Any]], limit: int | None, order: str,
                   date_from: date | None, date_to: date | None) -> tuple[list[dict[str, Any]], int]:
    """Filter inclusively by publication date, then select N in requested direction."""
    dated = []
    unknown_dates = 0
    for entry in entries:
        published = publication_date(entry)
        if published is None:
            if date_from or date_to:
                unknown_dates += 1
                continue
            dated.append((None, entry))
            continue
        if date_from and published < date_from:
            continue
        if date_to and published > date_to:
            continue
        dated.append((published, entry))

    # Channel listings are not required to be consistently ordered by yt-dlp,
    # so use publication dates whenever available. Unknown dates sort last.
    if limit is not None:
        if not any(published is not None for published, _ in dated):
            # The YouTube channel Videos tab is newest-first when flat entries lack dates.
            dated = dated[:limit] if order == "newest" else dated[-limit:]
        else:
            dated.sort(key=lambda pair: pair[0] or date.min)
            if order == "newest":
                dated = list(reversed(dated))[:limit]
            else:
                dated = dated[:limit]
    selected = [entry for _, entry in dated]
    # Processing and Markdown output remain chronological in either selection mode.
    selected.sort(key=lambda item: (publication_date(item) is None,
                                    publication_date(item) or date.max,
                                    str(item.get("title", "")).casefold()))
    return selected, unknown_dates


def discover(url: str, cookies: Path | None) -> list[dict[str, Any]]:
    # A bare channel URL resolves to a container with tabs (Videos/Shorts/Live),
    # not necessarily the actual video listing. Explicitly select Videos.
    channel_match = re.match(r"(https?://www\.youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+))(?:/?(?:\?.*)?)$", url)
    if channel_match:
        url = channel_match.group(1).rstrip("/") + "/videos"
    opts: dict[str, Any] = {"quiet": True, "ignoreerrors": True, "extract_flat": "in_playlist",
                            "skip_download": True, "no_warnings": True}
    if cookies:
        opts["cookiefile"] = str(cookies)
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(url, download=False)
    if not result:
        return []
    entries = result.get("entries")
    if entries is None:
        return [result]
    flat = [dict(e) for e in entries if e]
    # Some YouTube channel extractors still expose tabs instead of videos.
    if flat and all(e.get("_type") == "playlist" and e.get("entries") is None for e in flat):
        videos = next((e for e in flat if str(e.get("title", "")).casefold() in {"videos", "vidéos"}), None)
        if videos and videos.get("url"):
            return discover(videos["url"], cookies)
    return flat


def select_subtitle(info: dict[str, Any]) -> tuple[str, bool, bool] | None:
    """Prefer French source captions, then source captions in another language."""
    candidates = []
    for field in ("subtitles", "automatic_captions"):
        for language, tracks in (info.get(field) or {}).items():
            vtt_tracks = [track for track in tracks if track.get("ext") == "vtt"]
            if not vtt_tracks:
                continue
            translated = all(
                "tlang" in parse_qs(urlsplit(track.get("url") or "").query)
                for track in vtt_tracks
            )
            candidates.append((language, field == "subtitles", translated))

    def rank(candidate: tuple[str, bool, bool]) -> tuple[bool, int, bool, bool, str]:
        language, manual, translated = candidate
        code = language.casefold().replace("_", "-")
        base = code.split("-", 1)[0]
        language_priority = {"fr": 0, "en": 1}.get(base, 2)
        return translated, language_priority, not manual, not code.endswith("-orig"), code

    return min(candidates, key=rank, default=None)


def rate_limited(error: str | None) -> bool:
    return bool(error and re.search(r"HTTP (?:Error )?429\b", error, re.IGNORECASE))


def fetch_video(entry: dict[str, Any], work: Path, cookies: Path | None, retries: int, pause: float) -> tuple[dict[str, Any], Path | None, str | None]:
    vid = entry.get("id")
    url = entry.get("url") or video_url(entry)
    if not str(url).startswith("http"):
        url = f"https://www.youtube.com/watch?v={vid}"
    info: dict[str, Any] = entry
    last_error = "Aucun sous-titre disponible"
    probe_opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True}
    if cookies:
        probe_opts["cookiefile"] = str(cookies)
    if "subtitles" not in info and "automatic_captions" not in info:
        try:
            with yt_dlp.YoutubeDL(probe_opts) as ydl:
                info = ydl.extract_info(url, download=False) or info
        except Exception as exc:
            return info, None, f"{type(exc).__name__}: {exc}"

    track = select_subtitle(info)
    if track is None:
        return info, None, last_error
    selected, is_manual, translated = track
    language = selected.removesuffix("-orig")
    kind = "traduction automatique" if translated else "piste fournie" if is_manual else "transcription automatique originale"
    print(f"  Sous-titres choisis : {language} ({kind})", flush=True)
    caption = work / f"{vid}.{selected}.vtt"
    for attempt in range(retries + 1):
        opts: dict[str, Any] = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "writesubtitles": is_manual, "writeautomaticsub": not is_manual,
            "subtitleslangs": [re.escape(selected)], "noprogress": True,
            "subtitlesformat": "vtt", "outtmpl": str(work / "%(id)s.%(ext)s"),
            "ignoreerrors": False, "sleep_interval_subtitles": pause,
        }
        if cookies:
            opts["cookiefile"] = str(cookies)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True) or info
            if caption.is_file():
                info["caption_language"] = language
                return info, caption, None
            return info, None, last_error
        except Exception as exc:  # yt-dlp exposes network, age, privacy and availability errors here
            last_error = f"{type(exc).__name__}: {exc}"
            if rate_limited(last_error):
                break
            if attempt < retries:
                time.sleep(min(1.0, pause))
    return info, None, last_error


def estimate_tokens(text: str) -> int:
    # Conservative French/English prose estimate; no tokenizer/API is used.
    return max(1, (len(text) + 2) // 3)


def markdown_video(info: dict[str, Any], transcript: str) -> str:
    language = info.get("caption_language")
    language_line = f"- **Langue des sous-titres :** {language}\n" if language else ""
    return (
        f"## {info['title']}\n\n- **Date de publication :** {date_label(info)}\n"
        f"- **Lien :** {info['webpage_url']}\n{language_line}\n"
        f"### Transcription\n\n{transcript}\n\n---\n\n"
    )


def write_parts(output: Path, sections: list[str], limit: int) -> list[Path]:
    output.mkdir(parents=True, exist_ok=True)
    stem = output / "transcriptions"
    header = "# Transcriptions YouTube\n\n"
    chunks: list[str] = []
    current = header
    for section in sections:
        if estimate_tokens(current + section) > limit and current != header:
            chunks.append(current)
            current = header
        current += section
    if current != header or not chunks:
        chunks.append(current)
    paths = []
    for old in stem.parent.glob(f"{stem.name}_*.md"):
        old.unlink()
    for i, body in enumerate(chunks, 1):
        path = stem.with_name(f"{stem.name}_{i:03d}.md")
        path.write_text(body, encoding="utf-8")
        paths.append(path)
    return paths


def build_cached_markdown(output: Path, limit: int) -> tuple[list[Path], int]:
    work = output / ".captions"
    meta_path = output / "videos.json"
    known = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    sections = []
    failures = 0
    for vid, info in known.items():
        path = work / info["caption"] if info.get("caption") else None
        if not path or not path.exists():
            failures += 1
            continue
        cues = parse_vtt(path)
        if not cues:
            failures += 1
            continue
        label = date_label(info)
        transcript = "\n".join(f"[{timestamp(start)}] {text}" for start, text in cues)
        sections.append((label, markdown_video(info, transcript)))
    sections.sort(key=lambda item: (item[0] == "Date inconnue", item[0], item[1].casefold()))
    paths = write_parts(output, [section for _, section in sections], limit)
    missing = []
    for vid, info in known.items():
        if not info.get("caption"):
            missing.append(f"- [{info.get('title', vid)}]({info.get('webpage_url', video_url({'id': vid}))}) — transcription non récupérée")
    (output / "transcriptions_manquantes.md").write_text(
        "# Vidéos sans transcription récupérée\n\n" + ("\n".join(missing) if missing else "Aucune vidéo manquante dans le cache.\n"),
        encoding="utf-8")
    return paths, failures


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Exporte les sous-titres YouTube en Markdown, par vidéo ou chaîne.")
    parser.add_argument("url", help="URL d'une chaîne, playlist ou vidéo YouTube")
    parser.add_argument("-o", "--output", type=Path, default=Path("export_youtube"), help="Dossier de sortie")
    parser.add_argument("--cookies", type=Path, help="Fichier cookies.txt exporté depuis votre navigateur si nécessaire")
    parser.add_argument("--pause", type=float, default=1.0, help="Pause entre requêtes de sous-titres (secondes)")
    parser.add_argument("--retries", type=int, default=2, help="Tentatives par vidéo")
    parser.add_argument("--max-tokens", type=int, default=950_000, help="Plafond estimé par fichier Markdown")
    parser.add_argument("--build-only", action="store_true", help="Reconstruit les fichiers Markdown depuis le cache local, sans accéder à YouTube")
    parser.add_argument("--limit", type=int, help="Nombre maximal de vidéos à récupérer")
    parser.add_argument("--order", choices=("newest", "oldest"), default="newest",
                        help="Avec --limit : choisir les plus récentes (défaut) ou les plus anciennes")
    parser.add_argument("--date", "--from-date", dest="date_from", type=parse_date,
                        help="Date de début incluse (seule, récupère cette date et les vidéos suivantes)")
    parser.add_argument("--to-date", type=parse_date,
                        help="Date de fin incluse; avec --from-date, définit une plage de dates")
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    work = args.output / ".captions"
    work.mkdir(exist_ok=True)
    if args.cookies and not args.cookies.is_file():
        parser.error(f"Fichier cookies introuvable : {args.cookies}")
    if args.build_only:
        paths, failed = build_cached_markdown(args.output, max(1, args.max_tokens))
        print(f"Markdown reconstruit : {len(paths)} fichier(s); {failed} fichier(s) VTT illisible(s).")
        print("Fichiers : " + ", ".join(str(p) for p in paths))
        return 0
    if args.limit is not None and args.limit < 1:
        parser.error("--limit doit être supérieur ou égal à 1.")
    if args.date_from and args.to_date and args.date_from > args.to_date:
        parser.error("--from-date doit être antérieure ou égale à --to-date.")

    print(f"URL : {args.url}")
    print(f"Nombre : {args.limit if args.limit is not None else 'toutes les vidéos correspondantes'}")
    if args.limit is not None:
        print(f"Ordre de sélection : {'plus récentes' if args.order == 'newest' else 'plus anciennes'}")
    print(f"Date de début incluse : {args.date_from.strftime('%d/%m/%Y') if args.date_from else 'aucune'}")
    print(f"Date de fin incluse : {args.to_date.strftime('%d/%m/%Y') if args.to_date else 'aucune'}")
    print(f"Dossier de sortie : {args.output.resolve()}")

    archive = args.output / "downloaded.txt"
    entries = discover(args.url, args.cookies)
    if not entries:
        print("Aucune vidéo trouvée. Vérifiez l'URL ou l'accès à la chaîne.", file=sys.stderr)
        return 1
    print(f"Vidéos présentes dans la chaîne : {len(entries)} (total de la liste, avant filtres)")
    if args.date_from or args.to_date:
        channel_listing = bool(re.match(
            r"https?://(?:www\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)(?:/videos)?/?(?:[?#].*)?$",
            args.url))
        entries = enrich_missing_dates(
            entries, args.cookies, args.pause,
            cutoff=args.date_from, newest_first=channel_listing)
    entries, unknown_dates = select_entries(entries, args.limit, args.order, args.date_from, args.to_date)
    if unknown_dates:
        print(f"Attention : {unknown_dates} vidéo(s) sans date connue ignorée(s) par le filtre de date.")
    print(f"Vidéos sélectionnées : {len(entries)}")
    if not entries:
        print("Aucune vidéo ne correspond aux critères.")
        return 0
    downloaded = {line.strip() for line in archive.read_text(encoding="utf-8").splitlines()} if archive.exists() else set()
    known: dict[str, dict[str, Any]] = {}
    failures: dict[str, str] = {}
    meta_path = args.output / "videos.json"
    if meta_path.exists():
        try:
            known = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            known = {}

    selected_ids = {entry.get("id") for entry in entries if entry.get("id")}
    interrupted_by_limit = False
    for index, entry in enumerate(entries, 1):
        vid = entry.get("id")
        if not vid:
            continue
        caption_files = list(work.glob(f"{vid}*.vtt"))
        if vid in downloaded and caption_files:
            continue
        print(f"[{index}/{len(entries)}] {entry.get('title') or vid}", flush=True)
        info, caption, error = fetch_video(entry, work, args.cookies, args.retries, args.pause)
        known[vid] = {"id": vid, "title": info.get("title") or entry.get("title") or vid,
                      "upload_date": info.get("upload_date") or entry.get("upload_date"),
                      "webpage_url": video_url(info), "caption": caption.name if caption else None,
                      "caption_language": info.get("caption_language")}
        if caption:
            with archive.open("a", encoding="utf-8") as f:
                f.write(vid + "\n")
            failures.pop(vid, None)
        else:
            failures[vid] = error or "Aucun sous-titre disponible"
            print(f"  Sous-titre indisponible : {failures[vid]}")
        meta_path.write_text(json.dumps(known, ensure_ascii=False, indent=2), encoding="utf-8")
        if rate_limited(error):
            print("YouTube a refusé la requête (HTTP 429). Récupération interrompue. "
                  "Réessayez plus tard avec le même dossier pour reprendre.", file=sys.stderr)
            interrupted_by_limit = True
            break

    sections = []
    selected_known = {vid: info for vid, info in known.items() if vid in selected_ids}
    for vid, info in selected_known.items():
        path = work / info["caption"] if info.get("caption") else None
        if not path or not path.exists():
            continue
        cues = parse_vtt(path)
        if not cues:
            failures[vid] = "Le fichier de sous-titres est vide ou illisible"
            continue
        transcript = "\n".join(f"[{timestamp(start)}] {text}" for start, text in cues)
        sections.append((date_label(info), markdown_video(info, transcript)))
    sections.sort(key=lambda item: (item[0] == "Date inconnue", item[0], item[1].casefold()))
    paths = []
    if sections or not interrupted_by_limit:
        paths = write_parts(args.output, [section for _, section in sections], max(1, args.max_tokens))
    failure_file = args.output / "transcriptions_manquantes.md"
    ordered = sorted(((vid, reason) for vid, reason in failures.items() if vid in selected_ids),
                     key=lambda item: (known.get(item[0], {}).get("upload_date") or "99999999", item[0]))
    failure_file.write_text("# Vidéos sans transcription récupérée\n\n" + ("\n".join(
        f"- [{known.get(vid, {}).get('title', vid)}]({video_url(known.get(vid, {'id': vid}))}) — {reason}"
        for vid, reason in ordered) if ordered else "Aucune vidéo manquante.\n"), encoding="utf-8")
    status = "Interrompu par YouTube" if interrupted_by_limit else "Terminé"
    print(f"\n{status} : {len(sections)} transcription(s), {len(failures)} échec(s).")
    if paths:
        print("Fichiers Markdown : " + ", ".join(str(p) for p in paths))
    print(f"Liste des manquantes : {failure_file}")
    print("Pour reprendre, relancez la même commande avec le même dossier de sortie.")
    return 75 if interrupted_by_limit else 0


def launch_gui() -> int:
    """Start the Windows Tk interface; subprocess output is shown in its log panel."""
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError:
        print("Tkinter est indisponible. Lancez le script avec des options en ligne de commande.", file=sys.stderr)
        return 2

    root = tk.Tk()
    root.title("Transcriptions YouTube")
    root.geometry("900x760")
    root.minsize(720, 600)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(1, weight=1)
    base_dir = Path(__file__).resolve().parent
    events: queue.Queue[tuple[str, Any]] = queue.Queue()
    process: subprocess.Popen[str] | None = None

    main = ttk.Frame(root, padding=12)
    main.grid(row=0, column=0, sticky="nsew")
    main.columnconfigure(1, weight=1)
    ttk.Label(main, text="Exporter les transcriptions YouTube", font=("Segoe UI", 15, "bold")).grid(
        row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

    url_var = tk.StringVar()
    output_var = tk.StringVar(value=str(base_dir / "export_youtube"))
    limit_var = tk.StringVar()
    order_var = tk.StringVar(value="newest")
    from_var = tk.StringVar()
    to_var = tk.StringVar()
    build_only_var = tk.BooleanVar(value=False)

    ttk.Label(main, text="URL de chaîne, playlist ou vidéo").grid(row=1, column=0, sticky="w", pady=4)
    url_entry = ttk.Entry(main, textvariable=url_var)
    url_entry.grid(row=1, column=1, columnspan=2, sticky="ew", pady=4)

    ttk.Label(main, text="Dossier d’export").grid(row=2, column=0, sticky="w", pady=4)
    ttk.Entry(main, textvariable=output_var).grid(row=2, column=1, sticky="ew", pady=4)
    def choose_output() -> None:
        selected = filedialog.askdirectory(initialdir=output_var.get() or str(base_dir))
        if selected:
            output_var.set(selected)
    ttk.Button(main, text="Parcourir…", command=choose_output).grid(row=2, column=2, padx=(6, 0), pady=4)

    options = ttk.LabelFrame(main, text="Sélection et récupération", padding=8)
    options.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 4))
    for column in (1, 3):
        options.columnconfigure(column, weight=1)
    ttk.Label(options, text="Nombre maximal de vidéos").grid(row=0, column=0, sticky="w", padx=4, pady=4)
    ttk.Entry(options, textvariable=limit_var, width=12).grid(row=0, column=1, sticky="ew", padx=4, pady=4)
    ttk.Label(options, text="Priorité").grid(row=0, column=2, sticky="w", padx=4, pady=4)
    ttk.Combobox(options, textvariable=order_var, values=("newest", "oldest"), state="readonly", width=12).grid(
        row=0, column=3, sticky="ew", padx=4, pady=4)
    ttk.Label(options, text="Depuis le (JJ/MM/AAAA)").grid(row=1, column=0, sticky="w", padx=4, pady=4)
    ttk.Entry(options, textvariable=from_var).grid(row=1, column=1, sticky="ew", padx=4, pady=4)
    ttk.Label(options, text="Jusqu’au (inclus, JJ/MM/AAAA)").grid(row=1, column=2, sticky="w", padx=4, pady=4)
    ttk.Entry(options, textvariable=to_var).grid(row=1, column=3, sticky="ew", padx=4, pady=4)
    ttk.Checkbutton(options, text="Reconstruire le Markdown depuis le cache sans accès réseau",
                    variable=build_only_var).grid(row=2, column=0, columnspan=4, sticky="w", padx=4, pady=(6, 2))

    controls = ttk.Frame(main)
    controls.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 2))
    status_var = tk.StringVar(value="Prêt")
    ttk.Label(controls, textvariable=status_var).pack(side="left", fill="x", expand=True)
    start_button = ttk.Button(controls, text="Démarrer")
    stop_button = ttk.Button(controls, text="Arrêter", state="disabled")
    stop_button.pack(side="right", padx=(6, 0))
    start_button.pack(side="right")

    log_frame = ttk.LabelFrame(root, text="Console de progression", padding=8)
    log_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
    log_frame.columnconfigure(0, weight=1)
    log_frame.rowconfigure(0, weight=1)
    log = tk.Text(log_frame, wrap="word", state="disabled", font=("Consolas", 9), height=18)
    scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=log.yview)
    log.configure(yscrollcommand=scrollbar.set)
    log.grid(row=0, column=0, sticky="nsew")
    scrollbar.grid(row=0, column=1, sticky="ns")
    log_frame.rowconfigure(1, weight=0)

    def append_log(text: str) -> None:
        log.configure(state="normal")
        log.insert("end", text)
        log.see("end")
        log.configure(state="disabled")

    def clear_log() -> None:
        log.configure(state="normal")
        log.delete("1.0", "end")
        log.configure(state="disabled")

    ttk.Button(log_frame, text="Vider la console", command=clear_log).grid(
        row=1, column=0, sticky="e", pady=(6, 0))

    def make_command() -> list[str]:
        url = url_var.get().strip()
        if not url:
            raise ValueError("Saisissez l’URL d’une chaîne, d’une playlist ou d’une vidéo.")
        try:
            limit = int(limit_var.get()) if limit_var.get().strip() else None
        except ValueError as exc:
            raise ValueError("Le nombre de vidéos doit être un nombre entier.") from exc
        if limit is not None and limit < 1:
            raise ValueError("Le nombre maximal de vidéos doit être supérieur à zéro.")
        command = [sys.executable, "-u", str(Path(__file__).resolve()), url,
                   "--output", str(Path(output_var.get().strip() or "export_youtube").expanduser()),
                   "--pause", "1", "--retries", "2", "--max-tokens", "950000",
                   "--order", order_var.get()]
        if limit is not None:
            command.extend(("--limit", str(limit)))
        if from_var.get().strip():
            command.extend(("--from-date", from_var.get().strip()))
        if to_var.get().strip():
            command.extend(("--to-date", to_var.get().strip()))
        if build_only_var.get():
            command.append("--build-only")
        return command

    def start_job() -> None:
        nonlocal process
        try:
            command = make_command()
            if from_var.get().strip():
                parse_date(from_var.get().strip())
            if to_var.get().strip():
                parse_date(to_var.get().strip())
        except (ValueError, argparse.ArgumentTypeError) as exc:
            messagebox.showerror("Options invalides", str(exc), parent=root)
            return
        if process and process.poll() is None:
            return
        filters = [
            f"URL : {url_var.get().strip()}",
            f"Nombre : {limit_var.get().strip() or 'toutes les vidéos correspondantes'}",
            f"Priorité : {'plus récentes' if order_var.get() == 'newest' else 'plus anciennes'}",
            f"Date de début : {from_var.get().strip() or 'aucune'} (incluse)",
            f"Date de fin : {to_var.get().strip() or 'aucune'} (incluse)",
            f"Dossier : {output_var.get().strip() or 'export_youtube'}",
        ]
        append_log("\n" + "=" * 72 + "\nFiltres appliqués\n" + "\n".join(filters) + "\nDémarrage…\n")
        status_var.set("Récupération en cours…")
        start_button.configure(state="disabled")
        stop_button.configure(state="normal")
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                command, cwd=base_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=flags)
        except OSError as exc:
            append_log(f"Impossible de démarrer le script : {exc}\n")
            status_var.set("Erreur de démarrage")
            start_button.configure(state="normal")
            stop_button.configure(state="disabled")
            return

        active_process = process
        def read_output() -> None:
            assert active_process is not None and active_process.stdout is not None
            for line in active_process.stdout:
                events.put(("line", line))
            events.put(("done", active_process.wait()))
        threading.Thread(target=read_output, daemon=True).start()

    def stop_job() -> None:
        if process and process.poll() is None:
            process.terminate()
            status_var.set("Arrêt demandé… les fichiers déjà récupérés seront conservés.")
            stop_button.configure(state="disabled")

    def pump_events() -> None:
        try:
            while True:
                kind, value = events.get_nowait()
                if kind == "line":
                    append_log(value)
                else:
                    if value == 75:
                        status_var.set("Interrompu par YouTube (HTTP 429)")
                    else:
                        status_var.set("Terminé" if value == 0 else f"Terminé avec le code {value}")
                    append_log(f"\nProcessus terminé (code {value}).\n")
                    start_button.configure(state="normal")
                    stop_button.configure(state="disabled")
        except queue.Empty:
            pass
        root.after(100, pump_events)

    start_button.configure(command=start_job)
    stop_button.configure(command=stop_job)
    def close_window() -> None:
        if process and process.poll() is None:
            if not messagebox.askyesno("Récupération en cours", "Arrêter la récupération et fermer la fenêtre ?", parent=root):
                return
            process.terminate()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", close_window)
    root.after(100, pump_events)
    url_entry.focus_set()
    root.mainloop()
    return 0


def main() -> int:
    if len(sys.argv) > 1:
        return cli_main()
    # On Windows, relaunch via pythonw when double-click started python.exe,
    # so the GUI appears without a second console window.
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if os.name == "nt" and pythonw.is_file() and Path(sys.executable).name.casefold() != "pythonw.exe":
        subprocess.Popen([str(pythonw), str(Path(__file__).resolve())], cwd=Path(__file__).resolve().parent)
        return 0
    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
