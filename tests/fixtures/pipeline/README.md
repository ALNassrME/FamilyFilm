Canned MockEngine answers for tests/test_pipeline.py (demo mode: `cfg = {"engine": "mock", "mock_dir": <this folder>}`).

They fit the synthetic movie `tests/make_test_media.py` kind `h264_srt_ass` reviewed with the default
9x7 contact sheets (one sheet, cells 0.000, 4.000, 5.250, 9.250, 13.750, 16.500, 20.500, 24.750, ...).
MockEngine looks up `<tag>.json` first, then `<family>.json` (the tag without its trailing number):
`subtitle_scan.json` and `sheet_scan.json` answer every request of their pass, `refine_NNN.json`
answers the close look at candidate CNNN (candidates sorted by start time).
