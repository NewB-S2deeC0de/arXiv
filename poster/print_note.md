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
- PDF: `93C2C11D7D9135271AA994BEB6C638B3F1CC1BDAEA311F27288A8111083D5857`
- HTML: `7A79E1A131DAC014F727AD29E90A13DD12C7DB3A3812796406339869CCFCA105`
- PNG: `41EF6473C3FEAB5A1225C5597CB19F816EC687544770D5A4BE23DCE2FD5DC2C0`

## Verification performed
- 1 page; all expected section headings present in extracted PDF text.
- Max text bounds: x = 1150.3 pt / 1189.9 pt page width; y = 1628.1 pt / 1684.1 pt page height.
- Largest internal vertical gap after the layout fix: 39.6 pt (~14 mm), remaining as intentional section spacing.
- No external network assets; poster renders offline.
