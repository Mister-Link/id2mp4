ID2Mp4

Purpose:
- Download audio from exact YouTube video IDs or URLs
- Look up likely YouTube video IDs from title/artist keywords

Setup:
- python -m venv .venv
- source .venv/bin/activate
- pip install -r requirements.txt
- ffmpeg must be available on PATH

Examples:
- .venv/bin/python id2mp4.py download Ind5ueYLyh0 --out ~/Music --playlist sample
- .venv/bin/python id2mp4.py download --csv tracks.csv --out ~/Music
- .venv/bin/python id2mp4.py find --title "Song Title" --artist "Artist Name"

CSV columns:
- video_id or id or youtube_id
- optional title_hint or title
- optional artist
- optional album
- optional playlist
