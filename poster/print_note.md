# Print note

## Final files
- `final_a2_academic_poster.pdf` — print-ready PDF.
- `a2_poster.html` — editable source; edit and re-print with Chrome.
- `preview.png` — 150 dpi preview (2479 × 3509 px).
- `research_brief.md` — evidence map and claim constraints.
- `poster_plan.md` — narrative, visual system and acceptance checklist.

## Print specification
- Format: **A2 portrait**, nominal 420 × 594 mm.
- PDF media box: 1189.92 × 1684.08 pt = 419.78 × 594.11 mm (Chrome rounds CSS `mm` by < 0.25 mm).
- Page count: 1.
- Text: vector; fonts embedded by Chrome (ArialMT / Arial-BoldMT / Consolas / Consolas-Bold).
- Preview: 150 dpi; print target is vector so no raster-resolution limit on text.
- Colors: navy `#10243a`, teal `#0f8b8d`, amber `#d99a2b`, light gray `#f4f6f8`.

## Regeneration
```powershell
& 'C:\Program Files\Google\Chrome\Application\chrome.exe' --headless --disable-gpu --no-pdf-header-footer --virtual-time-budget=10000 --print-to-pdf='D:\khdl_2\arXiv\poster\final_a2_academic_poster.pdf' 'file:///D:/khdl_2/arXiv/poster/a2_poster.html'
```

## SHA-256
- PDF: `39E1F9AD0B2D012FFA89424D2714FFAD84354161A6279455874099F9636C6444`
- HTML: `F291F7265E20376C0BDA070A82DBE46303E07BEB3D019DC75C372491EDF36DB9`
- PNG: `DFAEAD1C0F252B1A30063F9E08E0F6ABCC3D54EDA62321B1D01C12FF76E5400C`

## Verification performed
- 1 page; all expected section headings present in extracted PDF text.
- Max text bounds: x = 1151.7 pt / 1189.9 pt page width; y = 1627.3 pt / 1684.1 pt page height.
- No external network assets; poster renders offline.
