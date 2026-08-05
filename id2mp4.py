#!/usr/bin/env python3
import argparse
import csv
import pathlib
import re
import shutil
import subprocess
import sys
import time
import traceback
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover
from ytmusicapi import YTMusic


YTM_URL = "https://music.youtube.com/watch?v={vid}"
YT_URL = "https://www.youtube.com/watch?v={vid}"
YOUTUBE_CLIENTS = ["ios", "tv_embedded", "webremix"]
SEARCH_LIMIT = 12
CONFIDENCE_MIN = 0.6
RATE_LIMIT_S = 0.35
FILENAME_CHAR_MAP = str.maketrans({
	"\\": "＼",
	"/": "／",
	":": "：",
	"*": "＊",
	"?": "？",
	'"': "＂",
	"<": "＜",
	">": "＞",
	"|": "｜",
})
PENALTY_TERMS = {"live","remix","cover","sped","slowed","nightcore","8d","reverb","extended","mashup","edit","karaoke","instrumental","demo","tribute","soundalike"}
CAST_PENALTY_TERMS = {"cast","original cast","tribute band","musical","orchestra"}


class DownloadError(Exception):
	pass


def sanitize_name(name: str) -> str:
	text = (name or "").translate(FILENAME_CHAR_MAP)
	text = re.sub(r"[\x00-\x1f]+", "", text)
	text = re.sub(r"\s+", " ", text).strip().rstrip(". ")
	return text or "_"


def parse_video_id(value: str) -> str:
	text = (value or "").strip()
	if not text:
		raise ValueError("empty video ID")
	if "://" not in text and "/" not in text and "?" not in text and len(text) == 11:
		return text
	parsed = urlparse(text)
	host = parsed.netloc.lower()
	path = parsed.path.strip("/")
	if host in ("youtu.be", "www.youtu.be") and path:
		return path.split("/")[0]
	if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
		query_id = parse_qs(parsed.query).get("v")
		if query_id and query_id[0]:
			return query_id[0]
		parts = [part for part in path.split("/") if part]
		if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
			return parts[1]
	raise ValueError(f"could not extract a YouTube video ID from: {value}")


def split_title_hint(hint: str) -> tuple[str, str]:
	if " - " in hint:
		artist, _, title = hint.partition(" - ")
		return artist.strip(), title.strip()
	return "", hint.strip()


def make_track(
	video_id: str,
	*,
	title_hint: str = "",
	artist: str = "",
	album: str = "",
	playlist: str = "",
	track_no: int = 1,
) -> dict:
	artist_name = artist.strip()
	title = ""
	hint = title_hint.strip()
	if not artist_name and hint:
		artist_name, title = split_title_hint(hint)
	if not title:
		title = hint or video_id
	return {
		"video_id": video_id.strip(),
		"title": title,
		"artists": artist_name,
		"album": album.strip(),
		"playlist": playlist.strip(),
		"track_no": track_no,
		"disc_no": 1,
		"year": None,
	}


def read_csv_rows(path: pathlib.Path) -> list[dict]:
	errs = []
	for encoding in ("utf-8-sig", "utf-8"):
		try:
			text = path.read_text(encoding=encoding)
		except Exception as exc:
			errs.append(f"{encoding}: {exc}")
			continue
		lines = [line for line in text.splitlines() if line.strip()]
		if not lines:
			return []
		for delimiter in (",", ";"):
			try:
				reader = csv.DictReader(lines, delimiter=delimiter)
				rows = list(reader)
				if reader.fieldnames:
					return rows
			except Exception as exc:
				errs.append(f"{encoding}/{delimiter}: {exc}")
	raise ValueError("Failed to read CSV:\n" + "\n".join(errs))


def normalize_header(name: str) -> str:
	return "".join(ch for ch in (name or "").strip().lower() if ch.isalnum() or ch.isspace())


def header_alias(name: str) -> str:
	aliases = {
		"video_id": "video_id",
		"video id": "video_id",
		"youtube_id": "video_id",
		"youtube id": "video_id",
		"yt id": "video_id",
		"ytid": "video_id",
		"id": "video_id",
		"title_hint": "title_hint",
		"title hint": "title_hint",
		"title": "title_hint",
		"track name": "title_hint",
		"artist": "artist",
		"artist name": "artist",
		"artists": "artist",
		"album": "album",
		"playlist": "playlist",
		"playlist name": "playlist",
		"url": "url",
	}
	return aliases.get(normalize_header(name).replace("  ", " "), name)


def tracks_from_csv(path: pathlib.Path, playlist_filter: Optional[str], limit: Optional[int]) -> list[dict]:
	rows = read_csv_rows(path)
	tracks = []
	for row in rows:
		norm = {header_alias(key): (value or "").strip() for key, value in row.items() if key is not None}
		playlist = norm.get("playlist", "")
		if playlist_filter and playlist != playlist_filter:
			continue
		video_value = norm.get("video_id") or norm.get("url") or ""
		if not video_value:
			continue
		tracks.append(make_track(
			parse_video_id(video_value),
			title_hint=norm.get("title_hint", ""),
			artist=norm.get("artist", ""),
			album=norm.get("album", ""),
			playlist=playlist,
			track_no=len(tracks) + 1,
		))
		if limit and len(tracks) >= limit:
			break
	return tracks


def tracks_from_inputs(values: list[str], *, title_hint: str = "", artist: str = "", album: str = "", playlist: str = "") -> list[dict]:
	return [
		make_track(parse_video_id(value), title_hint=title_hint, artist=artist, album=album, playlist=playlist, track_no=index)
		for index, value in enumerate(values, start=1)
	]


def yt_dlp_bin() -> str:
	local = pathlib.Path(__file__).resolve().parent / ".venv" / "bin" / "yt-dlp"
	if local.exists():
		return str(local)
	found = shutil.which("yt-dlp")
	if found:
		return found
	raise RuntimeError("yt-dlp not found")


def ffmpeg_bin() -> str:
	found = shutil.which("ffmpeg")
	if found:
		return found
	raise RuntimeError("ffmpeg not found")


def run_capture(cmd: list[str]) -> subprocess.CompletedProcess[str]:
	return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def summarize_error(stderr: str, stdout: str) -> str:
	lines = [line.strip() for line in (stderr + "\n" + stdout).splitlines() if line.strip()]
	for line in reversed(lines):
		if "[download]" not in line:
			return line[:240]
	return "command failed"


def list_downloads(folder: pathlib.Path, base: str) -> list[pathlib.Path]:
	return sorted(
		[p for p in folder.iterdir() if p.is_file() and p.name.startswith(base + ".")],
		key=lambda path: path.stat().st_mtime,
		reverse=True,
	)


def cleanup_outputs(folder: pathlib.Path, base: str) -> None:
	for path in list_downloads(folder, base):
		try:
			path.unlink()
		except Exception:
			pass


def extractor_args(client: str) -> list[str]:
	return ["--extractor-args", f"youtube:player_client={client}"]


def normalize_to_m4a(src: pathlib.Path, dst: pathlib.Path) -> pathlib.Path:
	ffmpeg = ffmpeg_bin()
	tmp_dst = dst.with_name(dst.stem + ".normalized.m4a")
	if tmp_dst.exists():
		tmp_dst.unlink()
	proc = run_capture([ffmpeg, "-y", "-i", str(src), "-vn", "-sn", "-c:a", "copy", str(tmp_dst)])
	if proc.returncode == 0 and tmp_dst.exists():
		if src != dst and src.exists():
			src.unlink()
		tmp_dst.replace(dst)
		return dst
	proc = run_capture([ffmpeg, "-y", "-i", str(src), "-vn", "-sn", "-c:a", "aac", "-b:a", "192k", str(tmp_dst)])
	if proc.returncode == 0 and tmp_dst.exists():
		if src != dst and src.exists():
			src.unlink()
		tmp_dst.replace(dst)
		return dst
	raise DownloadError(f"failed to produce .m4a: {summarize_error(proc.stderr or '', proc.stdout or '')}")


def download_m4a(video_id: str, dst_dir: pathlib.Path, base_name: str) -> pathlib.Path:
	dst_dir.mkdir(parents=True, exist_ok=True)
	safe_base = sanitize_name(base_name)
	out_tpl = str(dst_dir / (safe_base + ".%(ext)s"))
	cleanup_outputs(dst_dir, safe_base)
	base_primary = [
		yt_dlp_bin(),
		"-f", "ba[ext=m4a]/bestaudio[ext=m4a]/bestaudio",
		"--no-playlist",
		"--force-overwrites",
		"--retries", "5",
		"--fragment-retries", "5",
		"--socket-timeout", "30",
	]
	base_fallback = [
		yt_dlp_bin(),
		"-f", "bestaudio",
		"--no-continue",
		"--no-playlist",
		"--force-overwrites",
		"--retries", "5",
		"--fragment-retries", "5",
		"--socket-timeout", "30",
	]
	last_detail = "no yt-dlp attempts recorded"
	for url in (YTM_URL.format(vid=video_id), YT_URL.format(vid=video_id)):
		for client in YOUTUBE_CLIENTS:
			for cmd_base in (base_primary, base_fallback):
				cmd = cmd_base + extractor_args(client) + ["-o", out_tpl, url]
				proc = run_capture(cmd)
				if proc.returncode == 0:
					candidates = list_downloads(dst_dir, safe_base)
					if not candidates:
						break
					return normalize_to_m4a(candidates[0], dst_dir / (safe_base + ".m4a"))
				last_detail = summarize_error(proc.stderr or "", proc.stdout or "")
	raise DownloadError(f"yt-dlp failed for m4a: {last_detail}")


def download_mp3(video_id: str, dst_dir: pathlib.Path, base_name: str, cbr_320: bool = False) -> pathlib.Path:
	dst_dir.mkdir(parents=True, exist_ok=True)
	safe_base = sanitize_name(base_name)
	tmp = dst_dir / (safe_base + ".tmp")
	if tmp.exists():
		tmp.unlink()
	cleanup_outputs(dst_dir, safe_base)
	base_cmd = [
		yt_dlp_bin(),
		"-f", "bestaudio",
		"--no-playlist",
		"--force-overwrites",
		"--retries", "5",
		"--fragment-retries", "5",
		"--socket-timeout", "30",
	]
	last_detail = "no yt-dlp attempts recorded"
	for url in (YTM_URL.format(vid=video_id), YT_URL.format(vid=video_id)):
		for client in YOUTUBE_CLIENTS:
			cmd = base_cmd + extractor_args(client) + ["-o", str(tmp), url]
			proc = run_capture(cmd)
			if proc.returncode == 0:
				src = tmp if tmp.exists() else (list_downloads(dst_dir, safe_base + ".tmp") or [None])[0]
				if not src:
					break
				dst = dst_dir / (safe_base + ".mp3")
				args = [ffmpeg_bin(), "-y", "-i", str(src)]
				if cbr_320:
					args += ["-codec:a", "libmp3lame", "-b:a", "320k"]
				else:
					args += ["-codec:a", "libmp3lame", "-q:a", "0"]
				args.append(str(dst))
				proc2 = run_capture(args)
				try:
					src.unlink()
				except Exception:
					pass
				if proc2.returncode != 0 or not dst.exists():
					raise DownloadError(f"ffmpeg mp3 transcode failed: {summarize_error(proc2.stderr or '', proc2.stdout or '')}")
				return dst
			last_detail = summarize_error(proc.stderr or "", proc.stdout or "")
	raise DownloadError(f"yt-dlp failed for mp3 temp: {last_detail}")


def yt_thumbnail_bytes(video_id: str) -> Optional[bytes]:
	for quality in ("maxresdefault", "sddefault", "hqdefault", "mqdefault", "default"):
		url = f"https://i.ytimg.com/vi/{video_id}/{quality}.jpg"
		try:
			response = requests.get(url, timeout=12)
			if response.status_code == 200 and response.content and len(response.content) > 1024:
				return response.content
		except Exception:
			pass
	return None


def tag_file(path: pathlib.Path, meta: dict, cover_bytes: Optional[bytes]) -> None:
	if path.suffix.lower() == ".mp3":
		try:
			EasyID3(path)
		except Exception:
			EasyID3.register_text_key("date", "TDRC")
			audio = EasyID3()
			audio.save(path)
		audio = EasyID3(path)
		audio["title"] = meta.get("title", "")
		audio["artist"] = meta.get("artists", "")
		audio["album"] = meta.get("album", "")
		if meta.get("year"):
			audio["date"] = str(meta["year"])
		if meta.get("track_no"):
			audio["tracknumber"] = str(meta["track_no"])
		if meta.get("disc_no"):
			audio["discnumber"] = str(meta["disc_no"])
		audio.save()
		if cover_bytes:
			id3 = ID3(path)
			id3.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes))
			id3.save(v2_version=3)
	else:
		mp4 = MP4(path)
		mp4["\xa9nam"] = meta.get("title", "")
		mp4["\xa9ART"] = [meta.get("artists", "")]
		mp4["\xa9alb"] = [meta.get("album", "")]
		if meta.get("year"):
			mp4["\xa9day"] = [str(meta["year"])]
		if meta.get("track_no"):
			mp4["trkn"] = [(int(meta["track_no"]), 0)]
		if meta.get("disc_no"):
			mp4["disk"] = [(int(meta["disc_no"]), 0)]
		if cover_bytes:
			mp4["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
		mp4.save()


def write_m3u(out_dir: pathlib.Path, playlist_name: str, tracks_done: list[dict], ext: str) -> pathlib.Path:
	playlist_dir = out_dir / sanitize_name(playlist_name)
	playlist_dir.mkdir(parents=True, exist_ok=True)
	path = playlist_dir / f"{sanitize_name(playlist_name)}.m3u8"
	with path.open("w", encoding="utf-8", errors="ignore") as handle:
		handle.write("#EXTM3U\n")
		handle.write(f"#EXTPLAYLIST:{playlist_name}\n")
		for track in tracks_done:
			title = track["title"]
			artists = track["artists"]
			album = track["album"]
			handle.write(f"#EXTINF:0,{artists} - {title}\n")
			handle.write(f"#EXTALBUM:{album}\n")
			handle.write(f"{sanitize_name(artists)} - {sanitize_name(title)}.{ext}\n")
	return path


def norm_text(value: str) -> str:
	text = (value or "").casefold()
	text = re.sub(r"\s+", " ", text)
	return text.strip()


def toks(value: str) -> set[str]:
	return {token for token in re.findall(r"\w+", norm_text(value)) if any(ch.isalnum() for ch in token)}


def duration_s(value) -> int:
	try:
		if value is None:
			return 0
		if isinstance(value, str):
			text = value.strip()
			if not text:
				return 0
			if ":" in text:
				total = 0
				for part in text.split(":"):
					total = total * 60 + int(part)
				return total
			return int(float(text))
		return int(value)
	except Exception:
		return 0


def result_author(result: dict, artists) -> str:
	for key in ("author", "channel", "uploader", "name"):
		value = result.get(key)
		if isinstance(value, str) and value.strip():
			return value.strip()
	if isinstance(artists, list):
		names = [artist.get("name", "").strip() for artist in artists if isinstance(artist, dict) and artist.get("name")]
		if names:
			return ", ".join(names)
	return ""


def clean_title_artist(title: str, artists: str) -> str:
	text = f"{title} {artists}".strip()
	text = re.sub(r"\s+", " ", text)
	text = text.replace(" - ", " ").replace("–", " ").replace("—", " ")
	return text.strip()


def strip_noise(title: str) -> str:
	text = re.sub(r"[\(\[][^\)\]]*[Ff]eat[^\)\]]*[\)\]]", " ", title)
	text = re.sub(r"[\(\[][Oo]fficial[^\)\]]*[\)\]]", " ", text)
	text = re.sub(r"[\(\[][Ll]ive[^\)\]]*[\)\]]", " ", text)
	text = re.sub(r"[\(\[][Rr]emix[^\)\]]*[\)\]]", " ", text)
	text = re.sub(r"[\(\)\[\]]", " ", text)
	return re.sub(r"\s+", " ", text).strip()


def query_variants(title: str, artists: str) -> list[str]:
	base = clean_title_artist(title, artists)
	clean = clean_title_artist(strip_noise(title), artists)
	variants = [base]
	if clean != base:
		variants.append(clean)
	if "&" in base:
		variants.append(base.replace("&", "and"))
	if re.search(r"\band\b", base, flags=re.I):
		variants.append(re.sub(r"\band\b", "&", base, flags=re.I))
	if "-" in base:
		variants.append(base.replace("-", " "))
	out = []
	seen = set()
	for item in variants:
		item = re.sub(r"\s+", " ", item).strip()
		if item and item not in seen:
			seen.add(item)
			out.append(item)
	return out


def candidate_artist_text(candidate: dict) -> str:
	if candidate.get("artists"):
		try:
			return ", ".join(artist.get("name", "") for artist in candidate["artists"])
		except Exception:
			pass
	return candidate.get("author", "") or ""


def score_candidate(title: str, artists: str, candidate: dict) -> float:
	title_overlap = len(toks(title) & toks(candidate.get("title") or "")) / max(1, len(toks(title)))
	artist_overlap = len(toks(artists) & toks(candidate_artist_text(candidate))) / max(1, len(toks(artists)))
	channel = norm_text(candidate.get("author") or "")
	channel_boost = 0.15 if ("topic" in channel or "official" in channel) else 0.0
	title_blob = norm_text((candidate.get("title") or "") + " " + candidate_artist_text(candidate))
	penalty = 0.0
	for term in PENALTY_TERMS:
		if term in title_blob:
			penalty += 0.10
	if artist_overlap == 0.0:
		for term in CAST_PENALTY_TERMS:
			if term in title_blob:
				penalty += 0.18
	if "tribute" in title_blob and artist_overlap < 0.5:
		penalty += 0.25
	return min(max(0.0, 0.45 * title_overlap + 0.35 * artist_overlap + channel_boost - penalty + 0.20), 0.99)


def search_candidates(title: str, artists: str, source_mode: str, limit: int) -> list[dict]:
	yt = YTMusic()
	seen = set()
	options = []
	for query in query_variants(title, artists):
		for search_filter, source in (("songs", "music"), ("videos", "videos")):
			if source_mode != "all" and source_mode != source:
				continue
			results = yt.search(query, filter=search_filter, limit=limit) or []
			for result in results:
				video_id = result.get("videoId")
				if not video_id or video_id in seen:
					continue
				seen.add(video_id)
				candidate = {
					"videoId": video_id,
					"title": result.get("title"),
					"artists": result.get("artists") if search_filter == "songs" else None,
					"author": result_author(result, result.get("artists")),
					"duration_seconds": duration_s(result.get("duration_seconds") or result.get("duration")),
					"source": source,
				}
				candidate["score"] = score_candidate(title, artists, candidate)
				options.append(candidate)
	return sorted(options, key=lambda item: (item["score"], 1 if item.get("source") == "music" else 0), reverse=True)


def command_find(args) -> int:
	results = search_candidates(args.title, args.artist, args.source, max(1, args.limit))
	filtered = [result for result in results if result["score"] >= CONFIDENCE_MIN]
	display = filtered or results
	if not display:
		print("No matches found.")
		return 1
	for index, result in enumerate(display[:args.limit], start=1):
		print(f"{index}. [{result['score']:.2f}] {result.get('author', '')} - {result.get('title', '')} ({int(result.get('duration_seconds') or 0)}s) [{result.get('source', 'unknown')}]")
		print(f"   id={result['videoId']}")
		print(f"   url=https://www.youtube.com/watch?v={result['videoId']}")
	return 0


def command_download(args) -> int:
	out_root = pathlib.Path(args.out).expanduser()
	tracks = []
	if args.csv:
		tracks.extend(tracks_from_csv(pathlib.Path(args.csv), args.playlist, args.limit))
	if args.inputs:
		direct_tracks = tracks_from_inputs(args.inputs, title_hint=args.title_hint or "", artist=args.artist or "", album=args.album or "", playlist=args.playlist or "")
		if args.limit:
			remaining = max(0, args.limit - len(tracks))
			direct_tracks = direct_tracks[:remaining]
		tracks.extend(direct_tracks)
	if not args.csv and not args.inputs:
		raise SystemExit("provide at least one video ID/URL or use --csv")
	if not tracks:
		print("No tracks selected.")
		return 1
	print(f"Tracks selected: {len(tracks)}")
	playlist_name = args.playlist or tracks[0].get("playlist") or "Downloads"
	dest_dir = out_root / sanitize_name(playlist_name)
	dest_dir.mkdir(parents=True, exist_ok=True)
	done_tracks = []
	for track in tracks:
		video_id = track["video_id"]
		title = track["title"]
		artists = track["artists"]
		label = f"{artists} — {title}" if artists else f"{title} (id={video_id})"
		base = f"{artists} - {title}" if artists else title
		try:
			if args.verbose:
				print(f"[dl] {label} → {args.format}")
			if args.format == "m4a":
				path = download_m4a(video_id, dest_dir, base)
			else:
				path = download_mp3(video_id, dest_dir, base, cbr_320=args.cbr320)
			tag_file(path, track, yt_thumbnail_bytes(video_id))
			print(f"[OK] {label}  ->  {path.name}")
			done_tracks.append(track)
		except Exception as exc:
			if args.verbose:
				traceback.print_exc()
			print(f"[FAIL] {label}: {str(exc)[:140]}")
		time.sleep(0.05)
	if not args.no_m3u and done_tracks:
		ext = "m4a" if args.format == "m4a" else "mp3"
		print(f"Wrote {write_m3u(out_root, playlist_name, done_tracks, ext)}")
	return 0


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Minimal YouTube ID audio grabber and ID finder.")
	subparsers = parser.add_subparsers(dest="command", required=True)

	download = subparsers.add_parser("download", help="Download audio for exact YouTube IDs or URLs")
	download.add_argument("inputs", nargs="*", help="One or more YouTube IDs or URLs")
	download.add_argument("--csv", help="CSV with a video_id/id/youtube_id column")
	download.add_argument("--out", required=True, help="Output folder")
	download.add_argument("--playlist", help="Playlist/output folder name, or CSV filter")
	download.add_argument("--title-hint", help="Filename/tag hint for direct inputs, e.g. 'Artist - Title'")
	download.add_argument("--artist", help="Artist tag for direct inputs")
	download.add_argument("--album", help="Album tag for direct inputs")
	download.add_argument("--format", choices=["m4a", "mp3"], default="m4a")
	download.add_argument("--cbr320", action="store_true", help="320kbps CBR for mp3 output")
	download.add_argument("--no-m3u", action="store_true")
	download.add_argument("--limit", type=int)
	download.add_argument("--verbose", "-v", action="store_true")
	download.set_defaults(func=command_download)

	find_parser = subparsers.add_parser("find", help="Find likely YouTube IDs from title/artist keywords")
	find_parser.add_argument("--title", required=True, help="Track title or main search text")
	find_parser.add_argument("--artist", default="", help="Artist name")
	find_parser.add_argument("--limit", type=int, default=5, help="How many matches to print")
	find_parser.add_argument("--source", choices=["all", "music", "videos"], default="all")
	find_parser.set_defaults(func=command_find)

	return parser


def main(argv: list[str]) -> int:
	args = build_parser().parse_args(argv[1:])
	return args.func(args)


if __name__ == "__main__":
	sys.exit(main(sys.argv))
